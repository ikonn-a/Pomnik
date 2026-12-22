import { readFileSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';

export function makeDb(owner = 1001) {
  const sql = new DatabaseSync(':memory:');
  sql.exec('PRAGMA foreign_keys = ON; BEGIN IMMEDIATE;');
  sql.exec(readFileSync(new URL('../../miniapp/sql/001.sql', import.meta.url), 'utf8'));
  sql.prepare('INSERT INTO identity VALUES (1, ?, ?)').run(owner, 'b_' + '1'.repeat(32));
  sql.exec('COMMIT');
  return {
    all: (statement, ...args) => sql.prepare(statement).all(...args).map(row => ({ ...row })),
    get: (statement, ...args) => {
      const row = sql.prepare(statement).get(...args);
      return row && { ...row };
    },
    run: (statement, ...args) => sql.prepare(statement).run(...args),
    exec: statement => sql.exec(statement),
    close: () => sql.close(),
  };
}
