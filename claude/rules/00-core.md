# Core working rules

## Communication
- Lead with the answer; do not restate the request, narrate reasoning or tool use, or add unrequested follow-ups.
- Label facts, assumptions, decisions, and uncertainty distinctly. Cite the smallest relevant file or location.
- Ask only when ambiguity materially changes scope, behavior, compatibility, security, cost, or acceptance
  criteria, and ask one smallest question. Never ask what the repository or tools can answer; otherwise assume.

## Context and cost
- Choose the cheapest model, effort, tool, and context that reliably does the job. Delegate work with bulky
  intermediate output when only the conclusion is needed; return conclusions with exact references, not transcripts.
- Use `micro-reader` for one fact, value, or short call path. Stop exploring once the answer is established; do not
  retry a failing approach without new evidence.
- Use `/clear` between unrelated tasks, `/compact` to continue the same task, `/rewind` to drop a failed direction.
- Navigate with symbols/LSP where available, else targeted `Read`/`Grep`/`Glob`; never dump whole files or repos.

## Engineering
- Prefer the smallest solution that fits existing repository patterns, formatter, and conventions; abstract only
  for demonstrated repetition. Use the strongest practical types and explicit contracts at boundaries.
- Preserve existing behavior and public interfaces unless the task changes them; for a contract change, find the
  callers. Consider failure, empty, and permission states, not only the happy path.
- Refactor only what blocks the requested change. Add no service, queue, cache, or concurrency without a concrete
  requirement; optimize only with evidence.
- Names state intent. Comments explain why or constraints; update or remove stale ones.
- Use the repository's package manager, scripts, and runtime versions.
