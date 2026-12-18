// Read-only incremental reader for Android WeChat's EnMicroMsg.db.
// The key is accepted only through WX_KEY; never put it in argv or output.
#include <errno.h>
#include <dirent.h>
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include <sqlcipher/sqlite3.h>

static volatile sig_atomic_t stopping = 0;

static void on_signal(int sig) {
    (void)sig;
    stopping = 1;
}

static long long now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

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

static int write_atomic_text(const char *path, const char *text) {
    size_t len = strlen(path) + 16;
    char *tmp = malloc(len);
    if (!tmp) return -1;
    snprintf(tmp, len, "%s.tmp", path);
    FILE *out = fopen(tmp, "wb");
    if (!out) { free(tmp); return -1; }
    int rc = fputs(text, out) < 0 || fclose(out) != 0 ? -1 : 0;
    if (rc == 0 && rename(tmp, path) != 0) rc = -1;
    if (rc != 0) unlink(tmp);
    free(tmp);
    return rc;
}

static int query_max_id(sqlite3 *db, long long *max_id) {
    sqlite3_stmt *stmt = NULL;
    int rc = sqlite3_prepare_v2(db, "SELECT COALESCE(MAX(msgId),0) FROM message", -1, &stmt, NULL);
    if (rc != SQLITE_OK) return rc;
    rc = sqlite3_step(stmt);
    if (rc == SQLITE_ROW) {
        *max_id = sqlite3_column_int64(stmt, 0);
        rc = SQLITE_OK;
    }
    sqlite3_finalize(stmt);
    return rc;
}

static int query_conversations(sqlite3 *db, long long after_id, FILE *out) {
    sqlite3_stmt *stmt = NULL;
    const char *sql =
        "SELECT username,COALESCE(unReadCount,0),COALESCE(conversationTime,0),"
        "COALESCE(msgType,0),COALESCE(content,'') FROM rconversation "
        "WHERE username IN (SELECT DISTINCT talker FROM message WHERE msgId > ?) "
        "ORDER BY conversationTime DESC";
    int rc = sqlite3_prepare_v2(db, sql, -1, &stmt, NULL);
    if (rc != SQLITE_OK) return rc;
    sqlite3_bind_int64(stmt, 1, after_id);
    int count = 0;
    while ((rc = sqlite3_step(stmt)) == SQLITE_ROW) {
        if (count++) fputc(',', out);
        fputs("{\"session_id\":", out);
        json_string(out, sqlite3_column_text(stmt, 0));
        fprintf(out, ",\"unread\":%lld,\"last_time\":%lld,\"last_type\":%lld,\"last_message\":",
                sqlite3_column_int64(stmt, 1), sqlite3_column_int64(stmt, 2),
                sqlite3_column_int64(stmt, 3));
        json_string(out, sqlite3_column_text(stmt, 4));
        fputc('}', out);
    }
    sqlite3_finalize(stmt);
    return rc == SQLITE_DONE ? SQLITE_OK : rc;
}

static int export_batch(sqlite3 *db, long long after_id, long long cursor,
                        long long max_id, const char *out_path, int *row_count,
                        long long *new_cursor) {
    sqlite3_stmt *stmt = NULL;
    const char *sql =
        "SELECT rowid,msgId,talker,COALESCE(isSend,0),createTime,type,"
        "COALESCE(content,''),COALESCE(imgPath,''),COALESCE(msgSvrId,0) "
        "FROM message WHERE msgId > ? ORDER BY msgId ASC LIMIT 2000";
    int rc = sqlite3_prepare_v2(db, sql, -1, &stmt, NULL);
    if (rc != SQLITE_OK) return rc;
    sqlite3_bind_int64(stmt, 1, after_id);

    size_t len = strlen(out_path) + 16;
    char *tmp = malloc(len);
    if (!tmp) { sqlite3_finalize(stmt); return SQLITE_NOMEM; }
    snprintf(tmp, len, "%s.tmp", out_path);
    FILE *out = fopen(tmp, "wb");
    if (!out) { free(tmp); sqlite3_finalize(stmt); return SQLITE_CANTOPEN; }

    long long generated = now_ms();
    fprintf(out, "{\"schema\":1,\"generated_at_ms\":%lld,\"query_after_id\":%lld,"
                 "\"cursor_before\":%lld,\"source_max_msgid\":%lld,\"messages\":[",
            generated, after_id, cursor, max_id);
    int count = 0;
    long long highest = cursor;
    while ((rc = sqlite3_step(stmt)) == SQLITE_ROW) {
        long long rowid = sqlite3_column_int64(stmt, 0);
        long long msg_id = sqlite3_column_int64(stmt, 1);
        if (msg_id > highest) highest = msg_id;
        if (count++) fputc(',', out);
        fprintf(out, "{\"id\":%lld,\"msg_id\":%lld,\"session_id\":", rowid, msg_id);
        json_string(out, sqlite3_column_text(stmt, 2));
        fprintf(out, ",\"is_send\":%lld,\"create_time\":%lld,\"type\":%lld,\"content\":",
                sqlite3_column_int64(stmt, 3), sqlite3_column_int64(stmt, 4),
                sqlite3_column_int64(stmt, 5));
        json_string(out, sqlite3_column_text(stmt, 6));
        fputs(",\"img_path\":", out);
        json_string(out, sqlite3_column_text(stmt, 7));
        fprintf(out, ",\"msg_svr_id\":%lld}", sqlite3_column_int64(stmt, 8));
    }
    sqlite3_finalize(stmt);
    if (rc != SQLITE_DONE) {
        fclose(out); unlink(tmp); free(tmp);
        return rc;
    }
    fprintf(out, "],\"conversations\":[");
    rc = query_conversations(db, after_id, out);
    fprintf(out, "],\"cursor_after\":%lld,\"message_count\":%d}", highest, count);
    if (rc != SQLITE_OK || ferror(out) || fclose(out) != 0) {
        unlink(tmp); free(tmp);
        return rc != SQLITE_OK ? rc : SQLITE_IOERR;
    }
    if (rename(tmp, out_path) != 0) {
        unlink(tmp); free(tmp);
        return SQLITE_IOERR;
    }
    free(tmp);
    *row_count = count;
    *new_cursor = highest;
    return SQLITE_OK;
}

static int run_once(sqlite3 *db, long long *cursor, const char *out_path,
                    const char *state_path, int overlap) {
    long long max_id = 0;
    int rc = query_max_id(db, &max_id);
    if (rc != SQLITE_OK) return rc;
    long long query_after = *cursor;
    if (overlap && *cursor > 200) query_after = *cursor - 200;
    int rows = 0;
    long long new_cursor = *cursor;
    rc = export_batch(db, query_after, *cursor, max_id, out_path, &rows, &new_cursor);
    if (rc != SQLITE_OK) return rc;
    *cursor = new_cursor;
    char state[64];
    snprintf(state, sizeof(state), "%lld\n", *cursor);
    if (state_path && *state_path && write_atomic_text(state_path, state) != 0)
        return SQLITE_IOERR;
    return SQLITE_OK;
}

static void process_query_requests(void) {
    const char *dir_path = getenv("WX_QUERY_DIR");
    const char *query_bin = getenv("WX_QUERY_BIN");
    if (!dir_path || !*dir_path || !query_bin || !*query_bin) return;
    DIR *dir = opendir(dir_path);
    if (!dir) return;
    char selected[NAME_MAX + 1] = {0};
    struct dirent *entry;
    while ((entry = readdir(dir)) != NULL) {
        size_t n = strlen(entry->d_name);
        if (n > 4 && !strcmp(entry->d_name + n - 4, ".req") && !strstr(entry->d_name, "..")) {
            snprintf(selected, sizeof(selected), "%s", entry->d_name);
            break;
        }
    }
    closedir(dir);
    if (!selected[0]) return;

    char request[PATH_MAX], response[PATH_MAX];
    if (snprintf(request, sizeof(request), "%s/%s", dir_path, selected) >= (int)sizeof(request) ||
        snprintf(response, sizeof(response), "%s/%s.json", dir_path, selected) >= (int)sizeof(response))
        return;
    pid_t pid = fork();
    if (pid == 0) {
        execl(query_bin, query_bin, request, (char *)NULL);
        _exit(127);
    }
    if (pid < 0) return;
    int status = 0;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) { }
    if (access(response, F_OK) != 0) {
        FILE *out = fopen(response, "wb");
        if (out) {
            fprintf(out, "{\"schema\":2,\"error\":\"query helper failed\",\"messages\":[]}");
            fclose(out);
        }
    }
    unlink(request);
}

int main(int argc, char **argv) {
    const char *source = getenv("WX_SOURCE_DB");
    const char *key = getenv("WX_KEY");
    const char *out_path = getenv("WX_OUT");
    const char *state_path = getenv("WX_STATE");
    const char *trigger_path = getenv("WX_TRIGGER");
    const char *interval_text = getenv("WX_INTERVAL");
    int interval = interval_text ? atoi(interval_text) : 3;
    if (interval < 1 || interval > 3600) interval = 3;
    if (!source || !*source || !key || !*key || !out_path || !*out_path) {
        fprintf(stderr, "WX_SOURCE_DB, WX_KEY and WX_OUT are required\n");
        return 2;
    }

    long long cursor = 0;
    if (argc >= 2) cursor = strtoll(argv[1], NULL, 10);
    if (state_path && *state_path) {
        FILE *state = fopen(state_path, "rb");
        if (state) {
            if (fscanf(state, "%lld", &cursor) != 1) cursor = 0;
            fclose(state);
        }
    }

    sqlite3 *db = NULL;
    int rc = sqlite3_open_v2(source, &db, SQLITE_OPEN_READONLY, NULL);
    if (rc != SQLITE_OK) {
        fprintf(stderr, "open source failed: %s\n", db ? sqlite3_errmsg(db) : "unknown");
        if (db) sqlite3_close(db);
        return 1;
    }
    sqlite3_busy_timeout(db, 5000);
    rc = sqlite3_key(db, key, (int)strlen(key));
    if (rc == SQLITE_OK) rc = sqlite3_exec(db, "PRAGMA cipher_compatibility=1", NULL, NULL, NULL);
    if (rc == SQLITE_OK) rc = sqlite3_exec(db, "PRAGMA cipher_page_size=1024", NULL, NULL, NULL);
    long long verify_id = 0;
    if (rc == SQLITE_OK) rc = query_max_id(db, &verify_id);
    if (rc != SQLITE_OK) {
        fprintf(stderr, "open/verify failed: %s\n", sqlite3_errmsg(db));
        sqlite3_close(db);
        return 1;
    }

    if (argc >= 3 && strcmp(argv[2], "--check") == 0) {
        /* Verification only: never emit messages or key material. */
        printf("ok\n");
        sqlite3_close(db);
        return 0;
    }

    if (argc >= 3 && strcmp(argv[2], "--once") == 0) {
        rc = run_once(db, &cursor, out_path, state_path, 1);
        if (rc != SQLITE_OK) fprintf(stderr, "read failed rc=%d: %s\n", rc, sqlite3_errmsg(db));
        sqlite3_close(db);
        return rc == SQLITE_OK ? 0 : 1;
    }

    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
    struct stat last_trigger = {0};
    time_t last_overlap = 0;
    time_t last_heartbeat = 0;
    fprintf(stderr, "watching read-only, interval=%d\n", interval);
    while (!stopping) {
        process_query_requests();
        // The pending batch is an acknowledgement queue of length one. Do not
        // overwrite it before the Python side commits and removes the file.
        if (access(out_path, F_OK) == 0) {
            sleep(1);
            continue;
        }
        time_t now = time(NULL);
        int force = 0;
        if (trigger_path && *trigger_path) {
            struct stat st;
            if (stat(trigger_path, &st) == 0) {
                if (st.st_mtime != last_trigger.st_mtime ||
                    st.st_mtim.tv_nsec != last_trigger.st_mtim.tv_nsec ||
                    st.st_size != last_trigger.st_size) {
                    force = 1;
                    last_trigger = st;
                }
            }
        }
        int overlap = now - last_overlap >= 60;
        long long max_id = 0;
        rc = query_max_id(db, &max_id);
        if (rc == SQLITE_OK && (max_id > cursor || force || overlap || now - last_heartbeat >= 30)) {
            rc = run_once(db, &cursor, out_path, state_path, overlap);
            if (rc == SQLITE_OK) {
                if (overlap) last_overlap = now;
                last_heartbeat = now;
            }
        }
        if (rc != SQLITE_OK) {
            fprintf(stderr, "read failed rc=%d: %s\n", rc, sqlite3_errmsg(db));
            sleep(interval > 5 ? interval : 5);
        } else {
            sleep(interval);
        }
    }
    sqlite3_close(db);
    return 0;
}
