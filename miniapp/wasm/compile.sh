#!/bin/sh
set -eu
mkdir -p out
emcc -Os -Icipher -Icrypto/include -DSQLITE_HAS_CODEC -DSQLCIPHER_CRYPTO_OPENSSL \
    -DSQLCIPHER_OMIT_MEMLOCK -include unistd.h -include errno.h -include sys/mman.h \
    -DSQLITE_EXTRA_INIT=sqlcipher_extra_init -DSQLITE_EXTRA_SHUTDOWN=sqlcipher_extra_shutdown \
    -DSQLITE_OS_OTHER=1 -DSQLITE_THREADSAFE=1 -DSQLITE_TEMP_STORE=3 -DSQLITE_ENABLE_FTS5 \
    -DSQLITE_OMIT_LOAD_EXTENSION -DSQLITE_OMIT_WAL -DSQLITE_DQS=0 -DSQLITE_SECURE_DELETE \
    -DSQLITE_DEFAULT_MEMSTATUS=0 -DSQLITE_DEFAULT_PAGE_SIZE=4096 \
    cipher/sqlite3.c opfs.c crypto/libcrypto.a -o out/cipher.js \
    -sMODULARIZE=1 -sEXPORT_ES6=1 -sENVIRONMENT=worker -sEXPORT_NAME=createCipher \
    -sALLOW_MEMORY_GROWTH=1 -sDYNAMIC_EXECUTION=0 -sFILESYSTEM=1 -sNO_EXIT_RUNTIME=1 \
    -sEXPORTED_RUNTIME_METHODS='["UTF8ToString"]' \
    -sEXPORTED_FUNCTIONS='["_malloc","_free","_open_store","_exec_sql","_prepare","_bind_text","_bind_blob","_bind_number","_close_store","_sqlite3_bind_null","_sqlite3_step","_sqlite3_finalize","_sqlite3_column_count","_sqlite3_column_name","_sqlite3_column_type","_sqlite3_column_double","_sqlite3_column_text","_sqlite3_column_blob","_sqlite3_column_bytes"]'
