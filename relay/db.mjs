// Local Node adapter for the small subset of D1 used by the relay.
import { DatabaseSync } from "node:sqlite";
import { readFileSync } from "node:fs";

export function openDB(path) {
  const db = new DatabaseSync(path);
  db.exec("PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000");
  try {
    db.exec("BEGIN IMMEDIATE");
    if (!db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='relay_pairs'").get()) {
      db.exec(readFileSync(new URL("./drizzle/0000_relay.sql", import.meta.url), "utf8"));
    }
    db.exec("COMMIT");
  } catch (error) {
    db.close();
    throw error;
  }

  function prepare(sql, args = []) {
    function execute() {
      const stmt = db.prepare(sql);
      if (stmt.columns().length) return { results: stmt.all(...args), success: true };
      return { results: [], success: true, meta: stmt.run(...args) };
    }
    return {
      bind: (...values) => prepare(sql, values),
      execute,
      run: async () => execute(),
      all: async () => execute(),
      async first(column) {
        const first = execute().results[0];
        if (!first) return null;
        return column === undefined ? first : first[column];
      },
    };
  }
  return {
    prepare,
    async batch(statements) {
      db.exec("BEGIN IMMEDIATE");
      try {
        const rows = statements.map((stmt) => stmt.execute());
        db.exec("COMMIT");
        return rows;
      } catch (error) {
        db.exec("ROLLBACK");
        throw error;
      }
    },
    close: () => db.close(),
  };
}
