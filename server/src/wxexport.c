#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sqlcipher/sqlite3.h>

static int exec_sql(sqlite3 *db, const char *sql, const char *label) {
    char *err = NULL;
    int rc = sqlite3_exec(db, sql, NULL, NULL, &err);
    if (rc != SQLITE_OK) {
        fprintf(stderr, "%s failed: %s\n", label, err ? err : sqlite3_errmsg(db));
        sqlite3_free(err);
        return rc;
    }
    return SQLITE_OK;
}

static int progress(void *p, int n) {
    (void)n;
    long long *steps = (long long *)p;
    (*steps)++;
    if ((*steps % 2000) == 0) {
        fprintf(stderr, "working...\n");
        fflush(stderr);
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 4 && argc != 3) {
        fprintf(stderr, "usage: %s <encrypted.db> <plain.db> [key]\n", argv[0]);
        return 2;
    }
    const char *src = argv[1], *dst = argv[2];
    const char *key = argc == 4 ? argv[3] : getenv("WX_KEY");
    if (!key || !*key) {
        fprintf(stderr, "key is required via argv or WX_KEY\n");
        return 2;
    }
    sqlite3 *db = NULL;
    // Export is performed on a root-private copy when the caller needs to avoid
    // touching the live WeChat database. SQLCipher's ATTACH/export path requires
    // a writable source handle for its temporary journal.
    int rc = sqlite3_open_v2(src, &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, NULL);
    if (rc != SQLITE_OK) {
        fprintf(stderr, "open source failed: %s\n", sqlite3_errmsg(db));
        if (db) sqlite3_close(db);
        return 1;
    }
    sqlite3_busy_timeout(db, 10000);
    rc = sqlite3_key(db, key, (int)strlen(key));
    if (rc != SQLITE_OK) { fprintf(stderr, "key failed\n"); return 1; }
    if (exec_sql(db, "PRAGMA cipher_compatibility=1;", "compat") != SQLITE_OK) return 1;
    if (exec_sql(db, "PRAGMA cipher_page_size=1024;", "page_size") != SQLITE_OK) return 1;

    char tmp[4096];
    snprintf(tmp, sizeof(tmp), "%s.tmp", dst);
    unlink(tmp);
    char *attach = sqlite3_mprintf("ATTACH DATABASE '%q' AS plaintext KEY '';", tmp);
    if (!attach) return 1;
    if (exec_sql(db, attach, "attach") != SQLITE_OK) { sqlite3_free(attach); return 1; }
    sqlite3_free(attach);

    long long steps = 0;
    sqlite3_progress_handler(db, 1000000, progress, &steps);
    fprintf(stderr, "exporting...\n");
    fflush(stderr);
    rc = exec_sql(db, "SELECT sqlcipher_export('plaintext');", "export");
    sqlite3_progress_handler(db, 0, NULL, NULL);
    if (rc != SQLITE_OK) {
        exec_sql(db, "DETACH DATABASE plaintext;", "detach");
        unlink(tmp);
        sqlite3_close(db);
        return 1;
    }
    if (exec_sql(db, "DETACH DATABASE plaintext;", "detach") != SQLITE_OK) return 1;
    sqlite3_close(db);
    if (rename(tmp, dst) != 0) {
        perror("rename");
        return 1;
    }
    fprintf(stderr, "done: %s\n", dst);
    return 0;
}
