import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {runInNewContext} from "node:vm";

const source = readFileSync(new URL("../ui/direct-subagents.js", import.meta.url), "utf8");
const {formatSubagentDuration} = runInNewContext(source + "\n({formatSubagentDuration})", {
  window: {}, document: {addEventListener() {}}
});

test("subagent elapsed time formats seconds, minutes and hours", () => {
  for (const [elapsed, label] of [[0, "0s"], [12_999, "12s"], [60_000, "1m 00s"], [185_000, "3m 05s"],
    [3_599_000, "59m 59s"], [3_600_000, "1h 00m"], [3_724_000, "1h 02m"]]) {
    assert.equal(formatSubagentDuration(elapsed), label);
  }
  for (const elapsed of [undefined, NaN, Infinity, -1]) assert.equal(formatSubagentDuration(elapsed), "");
});
