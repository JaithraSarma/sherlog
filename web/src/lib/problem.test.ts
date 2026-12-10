import { describe, expect, it } from "vitest";

import { ApiProblemError, decodeProblem, encodeProblem } from "./problem";

describe("API problems travel in the error digest", () => {
  it("round-trips copy with separators and non-ASCII text", () => {
    const problem = { title: "Can't reach the Sherlog API", detail: "Tried a;b%zz host. Check SHERLOG_API_URL — é" };
    expect(decodeProblem(encodeProblem(problem))).toEqual(problem);
    expect(decodeProblem(new ApiProblemError(problem).digest)).toEqual(problem);
  });

  it.each([undefined, "", "123456789", "SHERLOG_API_PROBLEM;only-one", "SHERLOG_API_PROBLEM;%zz;x", "SHERLOG_API_PROBLEM;a;b;c"])(
    "ignores the digest %j",
    (digest) => {
      expect(decodeProblem(digest)).toBeNull();
    },
  );
});
