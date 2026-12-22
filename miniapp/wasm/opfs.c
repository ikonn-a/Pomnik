/* SQLCipher VFS for a single dedicated worker. Both files are held by exclusive
 * OPFS sync handles for the life of the connection. No path supplied by SQL can
 * open an arbitrary file. An empty journal handle represents a deleted journal. */
#include <emscripten.h>
#include <sqlite3.h>
#include <stdio.h>
#include <string.h>

typedef struct {
    sqlite3_file file;
    int index;
} StoreFile;

static sqlite3 *db;

EM_JS(int, io_read, (int index, void *target, int amount, double at), {
    try {
        const view = HEAPU8.subarray(target, target + amount);
        const n = Module['handles'][index].read(view, {at});
        if (n < amount) view.fill(0, n);
        return n;
    } catch (e) { return -1; }
});

EM_JS(int, io_write, (int index, const void *source, int amount, double at), {
    try {
        return Module['handles'][index].write(HEAPU8.subarray(source, source + amount), {at});
    } catch (e) { return e.name === 'QuotaExceededError' ? -2 : -1; }
});

EM_JS(double, io_size, (int index), {
    try { return Module['handles'][index].getSize(); } catch (e) { return -1; }
});

EM_JS(int, io_truncate, (int index, double size), {
    try { Module['handles'][index].truncate(size); return 0; } catch (e) { return -1; }
});

EM_JS(int, io_flush, (int index), {
    try { Module['handles'][index].flush(); return 0; } catch (e) { return -1; }
});

EM_JS(int, fill_random, (int n, void *out), {
    crypto.getRandomValues(HEAPU8.subarray(out, out+n));
    return n;
});

static int index_of(sqlite3_file *f) { return ((StoreFile *)f)->index; }
static int close_file(sqlite3_file *f) { f->pMethods = NULL; return SQLITE_OK; }
static int read_file(sqlite3_file *f, void *out, int n, sqlite3_int64 at) {
    int got = io_read(index_of(f), out, n, (double)at);
    if (got < 0) return SQLITE_IOERR_READ;
    return got == n ? SQLITE_OK : SQLITE_IOERR_SHORT_READ;
}
static int write_file(sqlite3_file *f, const void *in, int n, sqlite3_int64 at) {
    int wrote = io_write(index_of(f), in, n, (double)at);
    if (wrote == -2) return SQLITE_FULL;
    return wrote == n ? SQLITE_OK : SQLITE_IOERR_WRITE;
}
static int resize_file(sqlite3_file *f, sqlite3_int64 n) {
    return io_truncate(index_of(f), (double)n) ? SQLITE_IOERR_TRUNCATE : SQLITE_OK;
}
static int sync_file(sqlite3_file *f, int flags) {
    return io_flush(index_of(f)) ? SQLITE_IOERR_FSYNC : SQLITE_OK;
}
static int size_file(sqlite3_file *f, sqlite3_int64 *size) {
    *size = (sqlite3_int64)io_size(index_of(f));
    return *size < 0 ? SQLITE_IOERR_FSTAT : SQLITE_OK;
}
/* Locks are stronger than SQLite requires: OPFS excludes even a second reader. */
static int lock_file(sqlite3_file *f, int level) { return SQLITE_OK; }
static int reserved(sqlite3_file *f, int *out) { *out = 0; return SQLITE_OK; }
static int control(sqlite3_file *f, int op, void *p) { return SQLITE_NOTFOUND; }
static int sector(sqlite3_file *f) { return 4096; }
static int capabilities(sqlite3_file *f) { return 0; }

static const sqlite3_io_methods methods = {
    1, close_file, read_file, write_file, resize_file, sync_file, size_file,
    lock_file, lock_file, reserved, control, sector, capabilities
};
static int file_index(const char *name) {
    if (!name) return -1;
    if (!strcmp(name, "/pomnik.db")) return 0;
    if (!strcmp(name, "/pomnik.db-journal")) return 1;
    return -1;
}
static int open_file(sqlite3_vfs *v, const char *name, sqlite3_file *f, int flags, int *out) {
    int index = file_index(name);
    if (index < 0 || (index == 0 && !(flags & SQLITE_OPEN_MAIN_DB))
        || (index == 1 && !(flags & SQLITE_OPEN_MAIN_JOURNAL))) return SQLITE_CANTOPEN;
    ((StoreFile *)f)->index = index;
    f->pMethods = &methods;
    if (out) *out = flags;
    return SQLITE_OK;
}
static int delete_file(sqlite3_vfs *v, const char *name, int sync) {
    if (file_index(name) != 1 || io_truncate(1, 0) || io_flush(1)) return SQLITE_IOERR_DELETE;
    return SQLITE_OK;
}
static int access_file(sqlite3_vfs *v, const char *name, int flags, int *exists) {
    int index = file_index(name);
    if (index == -1) { *exists = 0; return SQLITE_OK; }
    double size = io_size(index);
    if (size < 0) return SQLITE_IOERR_ACCESS;
    *exists = index == 0 || size > 0;
    return SQLITE_OK;
}
static int pathname(sqlite3_vfs *v, const char *name, int n, char *out) {
    if (file_index(name) < 0 || strlen(name) >= n) return SQLITE_CANTOPEN;
    sqlite3_snprintf(n, out, "%s", name);
    return SQLITE_OK;
}
static int randomness(sqlite3_vfs *v, int n, char *buf) { return fill_random(n, buf); }
static int sleep_us(sqlite3_vfs *v, int n) { return 0; }
static int current_time(sqlite3_vfs *v, double *out) {
    *out = EM_ASM_DOUBLE({ return Date.now(); }) / 86400000.0 + 2440587.5;
    return SQLITE_OK;
}
static sqlite3_vfs vfs = {
    .iVersion = 1, .szOsFile = sizeof(StoreFile), .mxPathname = 128, .zName = "opfs",
    .xOpen = open_file, .xDelete = delete_file, .xAccess = access_file,
    .xFullPathname = pathname, .xRandomness = randomness, .xSleep = sleep_us,
    .xCurrentTime = current_time
};
int sqlite3_os_init(void) { return sqlite3_vfs_register(&vfs, 1); }
int sqlite3_os_end(void) { return SQLITE_OK; }

int open_store(const char *key, int length, int create) {
    if (db) return SQLITE_MISUSE;
    int flags = SQLITE_OPEN_READWRITE | (create ? SQLITE_OPEN_CREATE : 0);
    int rc = sqlite3_open_v2("/pomnik.db", &db, flags, "opfs");
    if (rc != SQLITE_OK) return rc;
    return sqlite3_key(db, key, length);
}
int close_store(void) {
    int rc = sqlite3_close(db);
    if (rc == SQLITE_OK) db = NULL;
    return rc;
}
int exec_sql(const char *sql) { return sqlite3_exec(db, sql, NULL, NULL, NULL); }
int prepare(const char *sql, sqlite3_stmt **out) { return sqlite3_prepare_v2(db, sql, -1, out, NULL); }
int bind_text(sqlite3_stmt *s, int n, const char *p, int len) {
    return sqlite3_bind_text(s, n, p, len, SQLITE_TRANSIENT);
}
int bind_blob(sqlite3_stmt *s, int n, const void *p, int len) {
    return sqlite3_bind_blob(s, n, p, len, SQLITE_TRANSIENT);
}
int bind_number(sqlite3_stmt *s, int n, double value) {
    return sqlite3_bind_int64(s, n, (sqlite3_int64)value);
}
