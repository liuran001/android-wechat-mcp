// On-demand read-only query for Android WeChat message metadata.
// Request format: key=value lines; user text is hex-encoded UTF-8.
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <unistd.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <sqlcipher/sqlite3.h>

#define MAX_TERMS 8

typedef struct {
    char action[16];
    char kind[16];
    long long msg_id;
    long long start_ms;
    long long end_ms;
    int limit;
    int offset;
    int ascending;
    char *session;
    char *path;
    char *name;
    char *terms[MAX_TERMS];
    int term_count;
    long long ids[256];
    int id_count;
} Query;

static void json_string(FILE *out, const unsigned char *text) {
    fputc('"', out);
    if (text) {
        for (const unsigned char *p = text; *p; ++p) {
            switch (*p) {
                case '"': fputs("\\\"", out); break;
                case '\\': fputs("\\\\", out); break;
                case '\b': fputs("\\b", out); break;
                case '\f': fputs("\\f", out); break;
                case '\n': fputs("\\n", out); break;
                case '\r': fputs("\\r", out); break;
                case '\t': fputs("\\t", out); break;
                default:
                    if (*p < 0x20) fprintf(out, "\\u%04x", *p);
                    else fputc(*p, out);
            }
        }
    }
    fputc('"', out);
}

static int hex_value(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static char *hex_decode(const char *text) {
    size_t n = strlen(text);
    if (n % 2) return NULL;
    char *out = malloc(n / 2 + 1);
    if (!out) return NULL;
    for (size_t i = 0; i < n; i += 2) {
        int a = hex_value(text[i]), b = hex_value(text[i + 1]);
        if (a < 0 || b < 0) { free(out); return NULL; }
        out[i / 2] = (char)((a << 4) | b);
    }
    out[n / 2] = 0;
    return out;
}

static void free_query(Query *q) {
    free(q->session);
    free(q->path);
    free(q->name);
    for (int i = 0; i < q->term_count; ++i) free(q->terms[i]);
}

static int parse_request(const char *path, Query *q) {
    memset(q, 0, sizeof(*q));
    strcpy(q->action, "search");
    strcpy(q->kind, "all");
    q->limit = 50;
    FILE *in = fopen(path, "rb");
    if (!in) return -1;
    char line[8192];
    char *decoded_query = NULL;
    int rc = 0;
    while (fgets(line, sizeof(line), in)) {
        line[strcspn(line, "\r\n")] = 0;
        char *eq = strchr(line, '=');
        if (!eq) continue;
        *eq = 0;
        const char *key = line, *value = eq + 1;
        if (!strcmp(key, "action")) snprintf(q->action, sizeof(q->action), "%s", value);
        else if (!strcmp(key, "kind")) snprintf(q->kind, sizeof(q->kind), "%s", value);
        else if (!strcmp(key, "msg_id")) q->msg_id = strtoll(value, NULL, 10);
        else if (!strcmp(key, "start_ms")) q->start_ms = strtoll(value, NULL, 10);
        else if (!strcmp(key, "end_ms")) q->end_ms = strtoll(value, NULL, 10);
        else if (!strcmp(key, "limit")) q->limit = atoi(value);
        else if (!strcmp(key, "offset")) q->offset = atoi(value);
        else if (!strcmp(key, "order")) q->ascending = !strcmp(value, "asc");
        else if (!strcmp(key, "session_hex")) { free(q->session); q->session = hex_decode(value); }
        else if (!strcmp(key, "path_hex")) { free(q->path); q->path = hex_decode(value); }
        else if (!strcmp(key, "name_hex")) { free(q->name); q->name = hex_decode(value); }
        else if (!strcmp(key, "query_hex")) { free(decoded_query); decoded_query = hex_decode(value); }
        else if (!strcmp(key, "msg_ids")) {
            char *save = NULL;
            for (char *part = strtok_r((char *)value, ",", &save);
                 part && q->id_count < 256; part = strtok_r(NULL, ",", &save)) {
                long long id = strtoll(part, NULL, 10);
                if (id > 0) q->ids[q->id_count++] = id;
            }
        }
    }
    fclose(in);
    if (decoded_query) {
        char *save = NULL;
        char *token = strtok_r(decoded_query, " \t\r\n", &save);
        while (token && q->term_count < MAX_TERMS) {
            if (*token) q->terms[q->term_count++] = strdup(token);
            token = strtok_r(NULL, " \t\r\n", &save);
        }
    }
    free(decoded_query);
    if (q->limit < 1 || q->limit > 200) q->limit = 50;
    if (q->offset < 0 || q->offset > 100000) q->offset = 0;
    return rc;
}

static char *like_pattern(const char *term) {
    size_t n = strlen(term);
    char *out = malloc(n * 2 + 3);
    if (!out) return NULL;
    char *p = out;
    *p++ = '%';
    for (const char *s = term; *s; ++s) {
        if (*s == '\\' || *s == '%' || *s == '_') *p++ = '\\';
        *p++ = *s;
    }
    *p++ = '%';
    *p = 0;
    return out;
}

static int append_text(char *dst, size_t size, const char *text) {
    size_t used = strlen(dst), need = strlen(text);
    if (used + need + 1 > size) return -1;
    memcpy(dst + used, text, need + 1);
    return 0;
}

static int export_messages(sqlite3 *db, const Query *q, const char *request_path) {
    char where[4096] = "";
    if (q->id_count > 0) {
        append_text(where, sizeof(where), " WHERE msgId IN (");
        for (int i = 0; i < q->id_count; ++i) {
            if (i) append_text(where, sizeof(where), ",");
            append_text(where, sizeof(where), "?");
        }
        append_text(where, sizeof(where), ")");
    } else if (!strcmp(q->action, "get")) {
        append_text(where, sizeof(where), " WHERE msgId=?");
    } else {
        append_text(where, sizeof(where), " WHERE 1=1");
        if (q->session && *q->session) append_text(where, sizeof(where), " AND talker=?");
        if (!strcmp(q->kind, "file")) {
            append_text(where, sizeof(where),
                " AND (((type & 65535)=6) OR ((type & 65535)=49 AND content LIKE '%<type>6</type>%'))");
        } else if (!strcmp(q->kind, "app")) {
            append_text(where, sizeof(where), " AND (type & 65535)=49");
        } else if (!strcmp(q->kind, "media")) {
            append_text(where, sizeof(where), " AND (type & 65535) IN (3,34,42,43,47,48,50,51,62)");
        } else if (!strcmp(q->kind, "image")) {
            append_text(where, sizeof(where), " AND (type & 65535)=3");
        } else if (!strcmp(q->kind, "voice")) {
            append_text(where, sizeof(where), " AND (type & 65535)=34");
        } else if (!strcmp(q->kind, "video")) {
            append_text(where, sizeof(where), " AND (type & 65535) IN (43,62)");
        } else if (!strcmp(q->kind, "emoji")) {
            append_text(where, sizeof(where), " AND (type & 65535)=47");
        }
        for (int i = 0; i < q->term_count; ++i)
            append_text(where, sizeof(where), " AND content LIKE ? ESCAPE '\\'");
        if (q->start_ms > 0) append_text(where, sizeof(where), " AND createTime>=?");
        if (q->end_ms > 0) append_text(where, sizeof(where), " AND createTime<=?");
    }

    char sql[4600];
    snprintf(sql, sizeof(sql),
        "SELECT rowid,msgId,talker,COALESCE(isSend,0),createTime,type,"
        "COALESCE(content,''),COALESCE(imgPath,''),COALESCE(msgSvrId,0),"
        "COALESCE(reserved,''),COALESCE(transContent,'') FROM message%s "
        "ORDER BY createTime %s LIMIT %d OFFSET %d",
        where, q->ascending ? "ASC" : "DESC", q->limit, q->offset);
    sqlite3_stmt *stmt = NULL;
    int rc = sqlite3_prepare_v2(db, sql, -1, &stmt, NULL);
    if (rc != SQLITE_OK) return rc;
    int bind = 1;
    if (q->id_count > 0) {
        for (int i = 0; i < q->id_count; ++i) sqlite3_bind_int64(stmt, bind++, q->ids[i]);
    } else if (!strcmp(q->action, "get")) sqlite3_bind_int64(stmt, bind++, q->msg_id);
    else {
        if (q->session && *q->session) sqlite3_bind_text(stmt, bind++, q->session, -1, SQLITE_TRANSIENT);
        char *patterns[MAX_TERMS] = {0};
        for (int i = 0; i < q->term_count; ++i) {
            patterns[i] = like_pattern(q->terms[i]);
            if (!patterns[i]) { for (int j = 0; j < i; ++j) free(patterns[j]); sqlite3_finalize(stmt); return SQLITE_NOMEM; }
            sqlite3_bind_text(stmt, bind++, patterns[i], -1, SQLITE_TRANSIENT);
        }
        for (int i = 0; i < MAX_TERMS; ++i) free(patterns[i]);
        if (q->start_ms > 0) sqlite3_bind_int64(stmt, bind++, q->start_ms);
        if (q->end_ms > 0) sqlite3_bind_int64(stmt, bind++, q->end_ms);
    }

    size_t path_len = strlen(request_path) + 32;
    char *out_path = malloc(path_len), *tmp = malloc(path_len);
    if (!out_path || !tmp) { free(out_path); free(tmp); sqlite3_finalize(stmt); return SQLITE_NOMEM; }
    snprintf(out_path, path_len, "%s.json", request_path);
    snprintf(tmp, path_len, "%s.tmp", out_path);
    FILE *out = fopen(tmp, "wb");
    if (!out) { free(out_path); free(tmp); sqlite3_finalize(stmt); return SQLITE_CANTOPEN; }
    const char *request_id = strrchr(request_path, '/');
    request_id = request_id ? request_id + 1 : request_path;
    fputs("{\"schema\":2,\"request_id\":", out);
    json_string(out, (const unsigned char *)request_id);
    fputs(",\"messages\":[", out);
    int count = 0;
    while ((rc = sqlite3_step(stmt)) == SQLITE_ROW) {
        if (count++) fputc(',', out);
        fprintf(out, "{\"id\":%lld,\"msg_id\":%lld,\"session_id\":",
                sqlite3_column_int64(stmt, 0), sqlite3_column_int64(stmt, 1));
        json_string(out, sqlite3_column_text(stmt, 2));
        fprintf(out, ",\"is_send\":%lld,\"create_time\":%lld,\"type\":%lld,\"content\":",
                sqlite3_column_int64(stmt, 3), sqlite3_column_int64(stmt, 4),
                sqlite3_column_int64(stmt, 5));
        json_string(out, sqlite3_column_text(stmt, 6));
        fputs(",\"img_path\":", out);
        json_string(out, sqlite3_column_text(stmt, 7));
        fprintf(out, ",\"msg_svr_id\":%lld,\"reserved\":", sqlite3_column_int64(stmt, 8));
        json_string(out, sqlite3_column_text(stmt, 9));
        fputs(",\"trans_content\":", out);
        json_string(out, sqlite3_column_text(stmt, 10));
        fputc('}', out);
    }
    sqlite3_finalize(stmt);
    fprintf(out, "],\"count\":%d}", count);
    int close_rc = fclose(out);
    if (rc != SQLITE_DONE || close_rc != 0) {
        unlink(tmp); free(out_path); free(tmp);
        return rc != SQLITE_DONE ? rc : SQLITE_IOERR;
    }
    if (rename(tmp, out_path) != 0) {
        unlink(tmp); free(out_path); free(tmp); return SQLITE_IOERR;
    }
    free(out_path); free(tmp);
    return SQLITE_OK;
}

static int safe_relative(const char *path) {
    if (!path || !*path || path[0] == '/' || strlen(path) > 3072) return 0;
    const char *p = path;
    while (*p) {
        const char *slash = strchr(p, '/');
        size_t n = slash ? (size_t)(slash - p) : strlen(p);
        if ((n == 2 && p[0] == '.' && p[1] == '.') ||
            (n == 1 && p[0] == '.')) return 0;
        for (size_t i = 0; i < n; ++i) if ((unsigned char)p[i] < 32) return 0;
        if (!slash) break;
        p = slash + 1;
    }
    return 1;
}

static int safe_output_name(const char *name) {
    if (!name || !*name || !strcmp(name, ".") || !strcmp(name, "..")) return 0;
    if (strchr(name, '/') || strchr(name, '\\') || strlen(name) > 220) return 0;
    for (const unsigned char *p = (const unsigned char *)name; *p; ++p) if (*p < 32) return 0;
    return 1;
}

static int mkdir_parents(char *path) {
    for (char *p = path + 1; *p; ++p) {
        if (*p != '/') continue;
        *p = 0;
        if (mkdir(path, 0700) != 0 && errno != EEXIST) return -1;
        *p = '/';
    }
    return mkdir(path, 0700) != 0 && errno != EEXIST ? -1 : 0;
}

static int handle_media(const Query *q, const char *source_db, const char *request_path) {
    char root[PATH_MAX], full[PATH_MAX], root_real[PATH_MAX], real[PATH_MAX];
    snprintf(root, sizeof(root), "%s", source_db);
    char *slash = strrchr(root, '/');
    if (!slash || !q->path || !safe_relative(q->path)) return SQLITE_MISUSE;
    *slash = 0;
    if (snprintf(full, sizeof(full), "%s/%s", root, q->path) >= (int)sizeof(full)) return SQLITE_MISUSE;

    size_t response_size = strlen(request_path) + 32;
    char *response = malloc(response_size), *tmp = malloc(response_size);
    if (!response || !tmp) { free(response); free(tmp); return SQLITE_NOMEM; }
    snprintf(response, response_size, "%s.json", request_path);
    snprintf(tmp, response_size, "%s.tmp", response);
    FILE *out = fopen(tmp, "wb");
    if (!out) { free(response); free(tmp); return SQLITE_CANTOPEN; }
    const char *request_id = strrchr(request_path, '/');
    request_id = request_id ? request_id + 1 : request_path;

    struct stat st;
    int exists = realpath(root, root_real) && realpath(full, real) &&
                 !strncmp(real, root_real, strlen(root_real)) &&
                 real[strlen(root_real)] == '/' && stat(real, &st) == 0 && S_ISREG(st.st_mode);
    unsigned char magic[32] = {0};
    size_t magic_len = 0;
    if (exists) {
        int fd = open(real, O_RDONLY | O_NOFOLLOW);
        if (fd >= 0) {
            ssize_t got = read(fd, magic, sizeof(magic));
            if (got > 0) magic_len = (size_t)got;
            close(fd);
        } else exists = 0;
    }

    int copied = 0;
    char export_path[PATH_MAX] = {0};
    if (exists && !strcmp(q->action, "media_copy")) {
        const char *name = q->name;
        if (!name || !*name) name = strrchr(q->path, '/');
        if (name && *name == '/') ++name;
        if (!name || !*name) name = q->path;
        const char *export_dir = getenv("WX_EXPORT_DIR");
        if (!export_dir || !*export_dir) export_dir = "/sdcard/Download/DSH-Go/wechat-mcp/exports";
        char dir_copy[PATH_MAX];
        if (!safe_output_name(name) || snprintf(dir_copy, sizeof(dir_copy), "%s", export_dir) >= (int)sizeof(dir_copy)) {
            exists = 0;
        } else if (mkdir_parents(dir_copy) != 0 ||
                   snprintf(export_path, sizeof(export_path), "%s/%s", export_dir, name) >= (int)sizeof(export_path)) {
            exists = 0;
        } else {
            int input = open(real, O_RDONLY | O_NOFOLLOW);
            char tmp_out[PATH_MAX];
            snprintf(tmp_out, sizeof(tmp_out), "%s.tmp.%d", export_path, (int)getpid());
            int output = input < 0 ? -1 : open(tmp_out, O_WRONLY | O_CREAT | O_TRUNC, 0600);
            int ok = input >= 0 && output >= 0;
            if (ok) {
                char buffer[1024 * 128];
                for (;;) {
                    ssize_t got = read(input, buffer, sizeof(buffer));
                    if (got == 0) break;
                    if (got < 0) { ok = 0; break; }
                    ssize_t done = 0;
                    while (done < got) {
                        ssize_t wrote = write(output, buffer + done, (size_t)(got - done));
                        if (wrote <= 0) { ok = 0; break; }
                        done += wrote;
                    }
                    if (!ok) break;
                }
            }
            if (input >= 0) close(input);
            if (output >= 0 && (fsync(output) != 0 || close(output) != 0)) ok = 0;
            if (ok && rename(tmp_out, export_path) == 0) copied = 1;
            else unlink(tmp_out);
        }
    }

    fputs("{\"schema\":2,\"request_id\":", out);
    json_string(out, (const unsigned char *)request_id);
    fprintf(out, ",\"exists\":%s,\"size\":%lld,\"mtime\":%lld,\"magic_hex\":\"",
            exists ? "true" : "false", exists ? (long long)st.st_size : 0LL,
            exists ? (long long)st.st_mtime : 0LL);
    for (size_t i = 0; i < magic_len; ++i) fprintf(out, "%02x", magic[i]);
    fputs("\",\"relative_path\":", out);
    json_string(out, (const unsigned char *)q->path);
    fprintf(out, ",\"copied\":%s,\"export_path\":", copied ? "true" : "false");
    json_string(out, (const unsigned char *)export_path);
    fputc('}', out);
    int rc = fclose(out) == 0 && rename(tmp, response) == 0 ? SQLITE_OK : SQLITE_IOERR;
    if (rc != SQLITE_OK) unlink(tmp);
    free(response); free(tmp);
    return rc;
}

static int run_accounts(const char *request_path) {
    pid_t pid = fork();
    if (pid == 0) {
        execl("/data/local/tmp/wechat-mcp/wxaccounts", "wxaccounts", (char *)NULL);
        _exit(127);
    }
    if (pid > 0) {
        int status = 0;
        while (waitpid(pid, &status, 0) < 0 && errno == EINTR) { }
    }
    FILE *manifest = fopen("/sdcard/Download/DSH-Go/wechat-mcp/accounts/manifest.json", "rb");
    if (!manifest) return SQLITE_CANTOPEN;
    fseek(manifest, 0, SEEK_END);
    long size = ftell(manifest);
    if (size < 0 || size > 2 * 1024 * 1024) { fclose(manifest); return SQLITE_TOOBIG; }
    rewind(manifest);
    char *data = malloc((size_t)size + 1);
    if (!data) { fclose(manifest); return SQLITE_NOMEM; }
    if (size && fread(data, 1, (size_t)size, manifest) != (size_t)size) {
        free(data); fclose(manifest); return SQLITE_IOERR;
    }
    fclose(manifest);
    data[size] = 0;
    while (size > 0 && (data[size - 1] == '\n' || data[size - 1] == '\r' || data[size - 1] == ' ')) data[--size] = 0;
    if (size > 0 && data[size - 1] == '}') data[--size] = 0;
    size_t response_size = strlen(request_path) + 32;
    char *response = malloc(response_size), *tmp = malloc(response_size);
    if (!response || !tmp) { free(data); free(response); free(tmp); return SQLITE_NOMEM; }
    snprintf(response, response_size, "%s.json", request_path);
    snprintf(tmp, response_size, "%s.tmp", response);
    FILE *out = fopen(tmp, "wb");
    if (!out) { free(data); free(response); free(tmp); return SQLITE_CANTOPEN; }
    fprintf(out, "{\"schema\":2,\"accounts\":");
    const char *accounts = strstr(data, "\"accounts\":");
    if (accounts) fputs(accounts + strlen("\"accounts\":"), out);
    else fputs("[]", out);
    fputs("}", out);
    int rc = fclose(out) == 0 && rename(tmp, response) == 0 ? SQLITE_OK : SQLITE_IOERR;
    if (rc != SQLITE_OK) unlink(tmp);
    free(data); free(response); free(tmp);
    return rc;
}

int main(int argc, char **argv) {
    if (argc != 2) { fprintf(stderr, "usage: wxquery <request.req>\n"); return 2; }
    Query q;
    if (parse_request(argv[1], &q) != 0) { fprintf(stderr, "invalid request\n"); return 2; }
    if (!strcmp(q.action, "accounts")) {
        int accounts_rc = run_accounts(argv[1]);
        free_query(&q);
        return accounts_rc == SQLITE_OK ? 0 : 1;
    }
    const char *source = getenv("WX_SOURCE_DB"), *key = getenv("WX_KEY");
    if (!source || !*source || !key || !*key) {
        fprintf(stderr, "WX_SOURCE_DB and WX_KEY are required\n"); free_query(&q); return 2;
    }
    if (!strcmp(q.action, "media_find")) {
        char root[PATH_MAX], full[PATH_MAX], real[PATH_MAX];
        snprintf(root, sizeof(root), "%s", source);
        char *slash = strrchr(root, '/');
        if (!slash) { free_query(&q); return 2; }
        *slash = 0;
        char *original_path = q.path;
        char *paths = strdup(q.path ? q.path : "");
        char *first = paths;
        char *selected = NULL;
        if (paths) {
            char *save = NULL;
            for (char *line = strtok_r(paths, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
                if (!safe_relative(line)) continue;
                if (snprintf(full, sizeof(full), "%s/%s", root, line) >= (int)sizeof(full)) continue;
                struct stat st;
                if (realpath(full, real) && stat(real, &st) == 0 && S_ISREG(st.st_mode)) {
                    selected = line;
                    break;
                }
            }
            q.path = selected ? selected : first;
        }
        int media_rc = handle_media(&q, source, argv[1]);
        q.path = NULL;
        free(original_path);
        free(paths);
        free_query(&q);
        return media_rc == SQLITE_OK ? 0 : 1;
    }
    if (!strcmp(q.action, "media_stat") || !strcmp(q.action, "media_copy")) {
        int media_rc = handle_media(&q, source, argv[1]);
        free_query(&q);
        return media_rc == SQLITE_OK ? 0 : 1;
    }
    sqlite3 *db = NULL;
    int rc = sqlite3_open_v2(source, &db, SQLITE_OPEN_READONLY, NULL);
    if (rc == SQLITE_OK) rc = sqlite3_key(db, key, (int)strlen(key));
    if (rc == SQLITE_OK) rc = sqlite3_exec(db, "PRAGMA cipher_compatibility=1", NULL, NULL, NULL);
    if (rc == SQLITE_OK) rc = sqlite3_exec(db, "PRAGMA cipher_page_size=1024", NULL, NULL, NULL);
    sqlite3_busy_timeout(db, 5000);
    if (rc == SQLITE_OK) rc = export_messages(db, &q, argv[1]);
    if (rc != SQLITE_OK) fprintf(stderr, "query failed rc=%d: %s\n", rc, db ? sqlite3_errmsg(db) : "unknown");
    if (db) sqlite3_close(db);
    free_query(&q);
    return rc == SQLITE_OK ? 0 : 1;
}
