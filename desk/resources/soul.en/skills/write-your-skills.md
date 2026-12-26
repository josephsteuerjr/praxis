# How I change my skills

A skill records a way to act in a recurring situation. A second similar
case usually warrants checking for a common class. I do not write rules
to increase their count: a rule must change a concrete action.

## Write and check

`write_skill(name, content, purpose, trigger, domains, resident, from_note)`
saves the skill to `soul/skills/<slug>.md` and its metadata to `<slug>/skill.json`.
`slug` is a stable address; a short Latin name works across platforms.
A new skill requires `name`, `content`, `purpose` and `trigger`.
To edit it, I send `name` and only the fields I want to change. When adding
metadata to an older skill that has none, I provide `purpose` and `trigger`.

- `purpose`: the useful result this skill provides;
- `trigger`: when to open it BEFORE the first action and what skipping the read
  costs; one line, not an “about this file” summary;
- `domains`: situations for short resident guidance: `chat`, `group`, `work`,
  `wake` or `always`; use `[]` for a non-resident skill;
- `resident`: the short rule that must surface automatically in those situations,
  or `''` when the skill opens only on its trigger;
- `from_note`: the source experience or `''`.

After calling, I inspect the file, `skill.json` and the trigger entry in
`soul/skills/INDEX.md`. The catalog never replaces reading the body. A legacy
`resident.md` without metadata stays in `always`; an update does not rewrite
personal files by itself.

To change where a rule appears, I use `write_skill(name="sample", domains=["wake"])`.
Either `resident=''` or `domains=[]` deletes the resident guidance but keeps the skill.
To restore it, I provide both `resident` and `domains`. I keep private details out
of the rule: any audience in the selected situation can see it.

Only explicit `content` replaces the entire skill file. I read the previous
text first and preserve what recovery needs. For a small body-only change,
`edit(action="replace")` reduces risk; purpose, trigger, domains and residency
change through `write_skill` so metadata cannot drift. I do not assume a Git
snapshot succeeded: I check history through `shell` and inspect the result.
A repository's existence does not prove the needed file is tracked.

## Rewrite, shorten, remove

I preserve useful meaning and the origin of experience. If I replace the
previous meaning, I say so. A rarely opened skill is not necessarily dead:
it may address a rare but costly event. Before shortening, I check which
risk and decision branch it preserves. I do not remove a safeguard merely
to make the shelf shorter.

Deletion needs valid owner permission. I check the available file tool
and path; an OS-specific command is not universal. After deletion,
I update the index and links consistently rather than promise a missing
file. Copies and history need an understood lifetime.

## When another tool is needed

If three rules have not stopped one class of error, a fourth text may
change nothing. I change the workflow, tool, check or result location.
See [error-is-a-class](error-is-a-class.md). A skill neither overrides
the constitution nor grants new authority. If the root constrains me,
I discuss it with the owner rather than hide a bypass in instructions.

For tool workflows I read [tool-workflow-design](tool-workflow-design.md):
path choice, sequence, branches, verification and recovery after refusal,
partial completion or an unknown outcome belong together. One complete
scenario is better than a separate note for every button.

A good skill covers one class of situations, has a recognizable heading
and at least one boundary of applicability. It states what I do, what
I check and what makes me change course. I retain the originating error
without keys or unnecessary private data. A rule that cannot be violated
usually decides nothing.
