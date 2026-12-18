// Read-only discovery of Android WeChat users/clones and offline key verification.
// Secrets are written only to root-private env files; stdout/manifest contain no keys.
#include <dirent.h>
#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>
#include <openssl/md5.h>
#include <sqlcipher/sqlite3.h>

extern int sqlite3_key(sqlite3 *, const void *, int);

#define MAX_ACCOUNTS 64
#define MAX_UINS 64

typedef struct {
    char id[64];
    int user_id;
    char hash_prefix[16];
    char source[PATH_MAX];
    char env_path[PATH_MAX];
    char pending[PATH_MAX];
    char trigger[PATH_MAX];
    char query_dir[PATH_MAX];
    char export_dir[PATH_MAX];
    char label[64];
    int openable;
} Account;

static Account accounts[MAX_ACCOUNTS];
static int account_count = 0;

static void trim(char *s) {
    size_t n = strlen(s);
    while (n && (s[n - 1] == '\n' || s[n - 1] == '\r' || s[n - 1] == ' ' || s[n - 1] == '\t')) s[--n] = 0;
    char *p = s;
    while (*p == ' ' || *p == '\t') p++;
    if (p != s) memmove(s, p, strlen(p) + 1);
}

static char *read_text(const char *path, size_t limit) {
    FILE *in = fopen(path, "rb");
    if (!in) return NULL;
    fseek(in, 0, SEEK_END);
    long size = ftell(in);
    if (size < 0 || (size_t)size > limit) { fclose(in); return NULL; }
    rewind(in);
    char *data = calloc((size_t)size + 1, 1);
    if (!data) { fclose(in); return NULL; }
    if (size && fread(data, 1, (size_t)size, in) != (size_t)size) { free(data); fclose(in); return NULL; }
    fclose(in);
    return data;
}

static void rc4_crypt(const unsigned char *key, size_t keylen,
                      const unsigned char *in, unsigned char *out, size_t len) {
    unsigned char s[256];
    for (int i = 0; i < 256; ++i) s[i] = (unsigned char)i;
    unsigned int j = 0;
    for (size_t i = 0; i < 256; ++i) {
        j = (j + s[i] + key[i % keylen]) & 255;
        unsigned char t = s[i]; s[i] = s[j]; s[j] = t;
    }
    unsigned int i = 0;
    j = 0;
    for (size_t n = 0; n < len; ++n) {
        i = (i + 1) & 255;
        j = (j + s[i]) & 255;
        unsigned char t = s[i]; s[i] = s[j]; s[j] = t;
        out[n] = in[n] ^ s[(s[i] + s[j]) & 255];
    }
}

static int contains_ci(const char *start, size_t len, const char *needle) {
    size_t n = strlen(needle);
    if (n > len) return 0;
    for (size_t i = 0; i + n <= len; ++i) {
        if (strncasecmp(start + i, needle, n) == 0) return 1;
    }
    return 0;
}

static int add_uin(long long *uins, int *count, long long value) {
    if (value == 0) return 0;
    for (int i = 0; i < *count; ++i) if (uins[i] == value) return 0;
    if (*count >= MAX_UINS) return 0;
    uins[(*count)++] = value;
    return 1;
}

static void collect_uins(const char *path, long long *uins, int *count) {
    char *text = read_text(path, 2 * 1024 * 1024);
    if (!text) return;
    char *p = text;
    while ((p = strstr(p, "name=\""))) {
        char *name = p + 6;
        char *end = strchr(name, '"');
        if (!end) break;
        if (contains_ci(name, (size_t)(end - name), "uin")) {
            char *v = strstr(end, "value=\"");
            if (v) {
                v += 7;
                char *ve = strchr(v, '"');
                if (ve) {
                    char saved = *ve; *ve = 0;
                    char *tail = NULL;
                    long long n = strtoll(v, &tail, 10);
                    if (tail && tail != v) add_uin(uins, count, n);
                    *ve = saved;
                }
            }
        }
        p = end + 1;
    }
    free(text);
}

static int verify_db(const char *source, const char *key) {
    sqlite3 *db = NULL;
    int rc = sqlite3_open_v2(source, &db, SQLITE_OPEN_READONLY, NULL);
    if (rc != SQLITE_OK) { if (db) sqlite3_close(db); return 0; }
    sqlite3_busy_timeout(db, 5000);
    sqlite3_key(db, key, (int)strlen(key));
    sqlite3_exec(db, "PRAGMA cipher_compatibility=1", NULL, NULL, NULL);
    sqlite3_exec(db, "PRAGMA cipher_page_size=1024", NULL, NULL, NULL);
    sqlite3_stmt *stmt = NULL;
    rc = sqlite3_prepare_v2(db, "SELECT count(*) FROM sqlite_master", -1, &stmt, NULL);
    if (rc == SQLITE_OK) {
        rc = sqlite3_step(stmt);
        sqlite3_finalize(stmt);
    }
    sqlite3_close(db);
    return rc == SQLITE_ROW || rc == SQLITE_DONE;
}

static int mkdir_p(const char *path, mode_t mode) {
    char tmp[PATH_MAX];
    if (snprintf(tmp, sizeof(tmp), "%s", path) >= (int)sizeof(tmp)) return -1;
    for (char *p = tmp + 1; *p; ++p) {
        if (*p != '/') continue;
        *p = 0;
        if (mkdir(tmp, mode) != 0 && errno != EEXIST) return -1;
        *p = '/';
    }
    return mkdir(tmp, mode) != 0 && errno != EEXIST ? -1 : 0;
}

static int write_env(const Account *a, const char *key) {
    char dir[PATH_MAX], tmp[PATH_MAX], state[PATH_MAX];
    snprintf(dir, sizeof(dir), "/data/local/tmp/wechat-mcp/accounts");
    if (mkdir_p(dir, 0700) != 0) return -1;
    if (snprintf(tmp, sizeof(tmp), "%s.tmp.%d", a->env_path, (int)getpid()) >= (int)sizeof(tmp)) return -1;
    FILE *out = fopen(tmp, "wb");
    if (!out) return -1;
    snprintf(state, sizeof(state), "/data/local/tmp/wechat-mcp/accounts/%s.cursor", a->id);
    int ok = fprintf(out,
        "WX_SOURCE_DB=%s\nWX_KEY=%s\nWX_OUT=%s\nWX_STATE=%s\nWX_TRIGGER=%s\n"
        "WX_QUERY_DIR=%s\nWX_QUERY_BIN=/data/local/tmp/wechat-mcp/wxquery\n"
        "WX_EXPORT_DIR=%s\n",
        a->source, key, a->pending, state, a->trigger,
        a->query_dir, a->export_dir) > 0;
    if (fclose(out) != 0) ok = 0;
    if (!ok) { unlink(tmp); return -1; }
    chmod(tmp, 0600);
    if (rename(tmp, a->env_path) != 0) { unlink(tmp); return -1; }
    return 0;
}

static void user_label(int uid, char *out, size_t size) {
    if (uid == 0) { snprintf(out, size, "机主"); return; }
    char path[PATH_MAX];
    snprintf(path, sizeof(path), "/data/system/users/%d.xml", uid);
    FILE *in = fopen(path, "rb");
    if (in) {
        fseek(in, 0, SEEK_END); long n = ftell(in); rewind(in);
        if (n > 0 && n < 2 * 1024 * 1024) {
            char *data = malloc((size_t)n + 1);
            if (data) {
                size_t got = fread(data, 1, (size_t)n, in);
                data[got] = 0;
                if (strstr(data, "CLONE")) { snprintf(out, size, "分身空间"); free(data); fclose(in); return; }
                if (strstr(data, "security space")) { snprintf(out, size, "安全空间"); free(data); fclose(in); return; }
                free(data);
            }
        }
        fclose(in);
    }
    snprintf(out, size, "Android 用户 %d", uid);
}

int main(void) {
    const char *shared = "/sdcard/Download/DSH-Go/wechat-mcp/accounts";
    mkdir_p(shared, 0777);
    DIR *users = opendir("/data/user");
    if (!users) { fprintf(stderr, "cannot read /data/user\n"); return 1; }
    struct dirent *ue;
    while ((ue = readdir(users)) != NULL) {
        char *end = NULL;
        long uid = strtol(ue->d_name, &end, 10);
        if (!end || *end || uid < 0 || uid > 100000) continue;
        char base[PATH_MAX], keyinfo[PATH_MAX], prefs[PATH_MAX];
        snprintf(base, sizeof(base), "/data/user/%ld/com.tencent.mm", uid);
        snprintf(keyinfo, sizeof(keyinfo), "%s/files/KeyInfo.bin", base);
        snprintf(prefs, sizeof(prefs), "%s/shared_prefs", base);
        char *enc = read_text(keyinfo, 1024);
        char imei[128] = "";
        if (enc) {
            size_t n = strlen(enc);
            unsigned char *dec = calloc(n + 1, 1);
            if (dec) {
                rc4_crypt((const unsigned char *)"_wEcHAT_", 8,
                          (const unsigned char *)enc, dec, n);
                snprintf(imei, sizeof(imei), "%s", (char *)dec);
                trim(imei);
                free(dec);
            }
            free(enc);
        }
        long long uins[MAX_UINS];
        int uin_count = 0;
        DIR *pd = opendir(prefs);
        if (pd) {
            struct dirent *pe;
            while ((pe = readdir(pd)) != NULL) {
                size_t len = strlen(pe->d_name);
                if (len < 4 || strcmp(pe->d_name + len - 4, ".xml")) continue;
                char path[PATH_MAX];
                snprintf(path, sizeof(path), "%s/%s", prefs, pe->d_name);
                collect_uins(path, uins, &uin_count);
            }
            closedir(pd);
        }
        char micro[PATH_MAX];
        snprintf(micro, sizeof(micro), "%s/MicroMsg", base);
        fprintf(stderr, "user=%ld keyinfo=%s uin_candidates=%d\n",
                uid, imei[0] ? "decoded" : "missing", uin_count);
        DIR *md = opendir(micro);
        if (!md) continue;
        struct dirent *me;
        while ((me = readdir(md)) != NULL) {
            if (strlen(me->d_name) != 32) continue;
            int hex = 1;
            for (int i = 0; i < 32; ++i) {
                char c = me->d_name[i];
                if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F'))) { hex = 0; break; }
            }
            if (!hex) continue;
            char source[PATH_MAX];
            snprintf(source, sizeof(source), "%s/%s/EnMicroMsg.db", micro, me->d_name);
            struct stat st;
            if (stat(source, &st) != 0 || !S_ISREG(st.st_mode)) continue;
            if (account_count >= MAX_ACCOUNTS) break;
            Account *a = &accounts[account_count];
            memset(a, 0, sizeof(*a));
            a->user_id = (int)uid;
            snprintf(a->hash_prefix, sizeof(a->hash_prefix), "%.8s", me->d_name);
            snprintf(a->id, sizeof(a->id), "u%d-%s", (int)uid, a->hash_prefix);
            snprintf(a->source, sizeof(a->source), "%s", source);
            snprintf(a->env_path, sizeof(a->env_path), "/data/local/tmp/wechat-mcp/accounts/%s.env", a->id);
            snprintf(a->pending, sizeof(a->pending), "%s/%s/pending.json", shared, a->id);
            snprintf(a->trigger, sizeof(a->trigger), "%s/%s/live.trigger", shared, a->id);
            snprintf(a->query_dir, sizeof(a->query_dir), "%s/%s/queries", shared, a->id);
            snprintf(a->export_dir, sizeof(a->export_dir), "%s/%s/exports", shared, a->id);
            user_label((int)uid, a->label, sizeof(a->label));
            char key[32] = "";
            if (imei[0] && uin_count) {
                for (int i = 0; i < uin_count && !a->openable; ++i) {
                    for (int sign = 0; sign < 2 && !a->openable; ++sign) {
                        char uin_text[64];
                        snprintf(uin_text, sizeof(uin_text), "%lld", sign ? -uins[i] : uins[i]);
                        char material[256];
                        snprintf(material, sizeof(material), "%s%s", imei, uin_text);
                        unsigned char digest[MD5_DIGEST_LENGTH];
                        MD5((const unsigned char *)material, strlen(material), digest);
                        char hex[15];
                        for (int j = 0; j < 7; ++j) sprintf(hex + 2 * j, "%02x", digest[j]);
                        hex[14] = 0;
                        memcpy(key, hex, 7);
                        key[7] = 0;
                        if (verify_db(source, key)) a->openable = 1;
                    }
                }
            }
            if (a->openable) write_env(a, key);
            account_count++;
        }
        closedir(md);
    }
    closedir(users);
    char manifest[PATH_MAX], tmp[PATH_MAX];
    snprintf(manifest, sizeof(manifest), "%s/manifest.json", shared);
    snprintf(tmp, sizeof(tmp), "%s.tmp.%d", manifest, (int)getpid());
    FILE *out = fopen(tmp, "wb");
    if (!out) { fprintf(stderr, "cannot write manifest\n"); return 1; }
    fputs("{\"schema\":1,\"accounts\":[", out);
    for (int i = 0; i < account_count; ++i) {
        Account *a = &accounts[i];
        if (i) fputc(',', out);
        fprintf(out, "{\"account_id\":\"%s\",\"user_id\":%d,\"account_hash_prefix\":\"%s\","
                     "\"label\":\"%s\",\"openable\":%s,\"env_path\":\"%s\","
                     "\"pending_file\":\"%s\",\"trigger_file\":\"%s\",\"query_dir\":\"%s\","
                     "\"export_dir\":\"%s\",\"source_present\":true}",
                a->id, a->user_id, a->hash_prefix, a->label,
                a->openable ? "true" : "false", a->env_path, a->pending,
                a->trigger, a->query_dir, a->export_dir);
    }
    fputs("]}", out);
    fclose(out);
    chmod(tmp, 0644);
    rename(tmp, manifest);
    printf("discovered=%d openable=", account_count);
    int openable = 0;
    for (int i = 0; i < account_count; ++i) openable += accounts[i].openable;
    printf("%d\n", openable);
    return 0;
}
