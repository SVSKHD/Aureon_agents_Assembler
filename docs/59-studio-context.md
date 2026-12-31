# Spasta Studio: what a project knows, and AI agents that come and go

An AI session must not need an old conversation. Whatever it has to know stands with the project,
in parts that can be read one by one. Code: `app/studio/context.py`, `app/api/v1/studio_context.py`,
migration 0073. Everything here is free and uses no AI by itself.

## Where what is kept

| What | Where |
|---|---|
| Brief, research, direction, shots, graphics, notes | `studio.project_context`, one row per version |
| Identity, voice, music, strategy and formats, skills, quality | `studio.brand_context`, one row per version |
| Script, storyboard, scene notes, sources per scene | the scenes of the timeline (`scene.meta`) |
| Narration, captions, sound, animation, 3D scenes, camera moves | the clips of the timeline |
| Corrections, in the person's words | `studio.corrections` |
| Tasks of AI agents: steps, checkpoint, tokens | `studio.agent_tasks` |
| Revisions, and which task made one | `studio.revisions` (`task_id`; null is a person) |
| Render dependencies, checks, approval | render plan, `qa`, `studio.approvals`, as before |

Nothing is kept twice. A context section is no part of what is published: changing one makes no
revision and ends no approval.

## Reading only what is needed

`GET .../context` answers with the revision, the scenes with their scripts, open tasks, the last
corrections, and **the list of sections with their size**. `?sections=brief&sections=shots` adds
their content, `?brand_sections=music` the brand's, `?scene_id=` the clips of one scene in short.

`PUT .../context/{section}` takes `base_version` and `changes`, a JSON merge patch. Growing lists
(sources, claims, shots, graphics, skills) are maps by id, so one entry is changed or removed without
sending the others. A wrong `base_version` is refused (409 `context_conflict`). At most 100 kB each.

`shots.{id}.spec` holds the parameters a shot was made from (camera, light, animation), `asset_id`
the file, `made_from` the fingerprint of the spec. A shot is made again only when those differ.

## A task

```
begin ──> working ──> done | failed
             │ ▲
       pause ▼ │ resume        cancel ──> cancelled
            paused
```

- An agent begins (`POST .../tasks`) with a goal, steps and, if it should be limited, `scene_ids`.
- Its edits carry the header `X-Studio-Task`; the MCP server adds it by itself. They are refused when
  the task is paused (409 `task_paused`) or over (409 `task_ended`), and when they touch anything but
  the task's scenes (422 `task_out_of_scope`). The usual revision check stays: a task is no lock.
- `report` stores steps, checkpoint and usage, and answers with `go_on` and with the revisions others
  made since. `continue` starts a later session from the checkpoint. A person's pause stays a pause.
- The pause holds back every change of an agent, whatever its route. The MCP server marks all it
  changes (`X-Studio-Agent`); while a task of the project is paused, a change without a task is
  refused too, and so are ending the paused task and beginning another one.
- Pausing, resuming and cancelling are not offered over MCP. They act between two edits; what was
  done stays and is undone like any other edit.
- `usage` counts one session of the agent and is added up over the sessions. What nobody reported is
  null, never 0. `scripts/studio_usage.py` reads it from Claude Code's own record.

The event stream tells `task` (the whole task) and `context` (project, section, version).

`apply_edits` and `apply_patches` take `correction`: the wish, in the person's words. It is kept in
the same transaction as the revision that answers it.

## One connection for one project

`studio_mcp.py serve --brand motiondozze --project <id> --allow edit` reaches nothing else. This is a
fence for the agent's tools, not a second login: the session file belongs to the person.

## Rolling back

0073 only adds, and the code before it reads and writes the new schema without a difference. But the
older release does not know the revision, and its `migrate` step, which every `docker compose up -d`
runs first, stops there. So:

- **The new tables are empty** (right after a release): the downgrade loses nothing. A failed
  deployment does it by itself (`ROLLBACK_SAFETY = "keep_data"`). By hand, with the **new** image:
  `docker compose run --rm --no-deps -T migrate python -m app.workers.migrate --downgrade-to 0072`,
  then the older images and `docker compose up -d`.
- **They hold something**: the downgrade refuses, and the database stays at 0073. Put the older images
  back and start only what runs, without `migrate`:
  `docker compose up -d --no-deps <the running services>`. What was written stays for the next
  release. Until then every start by hand needs `--no-deps`; containers that restart by themselves
  do not.
