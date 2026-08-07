/* Node test for the extension's pure matching logic. Run: node test/logic.test.js */
const L = require("../logic.js");

let ok = true;
function check(label, cond, extra) {
  console.log((cond ? "  PASS  " : "  FAIL  ") + label + (!cond && extra ? "  " + JSON.stringify(extra) : ""));
  ok = ok && cond;
}

// Build a hall: rows A..N (1..14), 14 columns. `freeLetters` are fully free.
function hall(freeLetters) {
  const letters = "ABCDEFGHIJKLMN".split("");
  const seatStatus = [];
  letters.forEach((L_, i) => {
    for (let c = 1; c <= 14; c++) {
      seatStatus.push({
        seatTitle: `${L_}${String(c).padStart(2, "0")}`,
        seatStatus: freeLetters.includes(L_) ? 1 : 0,
        rowPosition: i + 1, colPosition: c
      });
    }
  });
  return { seatTypes: [{ seatStatus }] };
}

console.log("\nbestBlock");
let b = L.bestBlock(hall(["K"]), 4);
check("finds 4 in the only free row", b.length === 4, b);
check("all in row K", b.every(s => s.startsWith("K")), b);
check("consecutive", b.every((s, i) => i === 0 ||
  Number(s.slice(1)) === Number(b[i - 1].slice(1)) + 1), b);

b = L.bestBlock(hall(["A", "K"]), 4);   // A (front) and K (middle) both free
check("prefers the middle row K over front row A", b[0].startsWith("K"), b);

// a row with a gap: E has cols 1..5 and 10..14 free — two runs of 5, no run of 6
function gappy() {
  const seatStatus = [];
  for (let c = 1; c <= 14; c++) {
    const free = (c <= 5 || c >= 10);
    seatStatus.push({ seatTitle: `E${String(c).padStart(2,"0")}`, seatStatus: free ? 1 : 0,
                      rowPosition: 5, colPosition: c });
  }
  return { seatTypes: [{ seatStatus }] };
}
check("respects gaps: no run of 6", L.bestBlock(gappy(), 6).length === 0);
check("but finds a run of 5 before the gap", L.bestBlock(gappy(), 5).length === 5,
      L.bestBlock(gappy(), 5));

check("empty hall yields nothing", L.bestBlock(hall([]), 2).length === 0);
check("asks for more than exist -> nothing", L.bestBlock(hall(["K"]), 15).length === 0);
check("single seat works", L.bestBlock(hall(["K"]), 1).length === 1);

console.log("\nmovieMatches");
check("blank movie matches anything", L.movieMatches({ movie: "" }, "The Odyssey"));
check("substring, case-insensitive", L.movieMatches({ movie: "spider" }, "Spider-Man: Brand New Day"));
check("non-match rejected", !L.movieMatches({ movie: "batman" }, "Spider-Man"));
check("null title safe", !L.movieMatches({ movie: "x" }, null));

console.log("\ntimeOk");
check("no constraint always ok", L.timeOk({}, "10:00:00"));
check("after-cutoff passes", L.timeOk({ timeAfter: "18:00:00" }, "19:00:00"));
check("before-cutoff fails", !L.timeOk({ timeAfter: "18:00:00" }, "11:00:00"));
check("exactly at cutoff passes", L.timeOk({ timeAfter: "18:00:00" }, "18:00:00"));

console.log("\nasList / asObj (API returns an error string in `data` on failure)");
check("asList passes arrays", Array.isArray(L.asList([1, 2])) && L.asList([1,2]).length === 2);
check("asList rejects an error string", L.asList("Request Failed").length === 0);
check("asObj passes objects", L.asObj({ a: 1 }).a === 1);
check("asObj rejects an array", Object.keys(L.asObj([1, 2])).length === 0);
check("asObj rejects an error string", Object.keys(L.asObj("nope")).length === 0);

console.log("\n" + (ok ? "ALL PASS" : "FAILURES ABOVE"));
process.exit(ok ? 0 : 1);
