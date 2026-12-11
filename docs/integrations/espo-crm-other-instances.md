# Using QFA flowcharts on other EspoCRM instances

Some instances (for example a National Society's CFM) store feedback in an entity with different entity and field names, such as `DehCase` instead of `CFeedbackData`. The QFA logic stays the same: an agent adapts the flowcharts from `main` to each instance's names. Every adapted flowchart carries its own mapping and history in its **Description**, so a later upgrade can be repeated without remapping by hand. Background: [#562](https://github.com/rodekruis/qualitative-feedback-analysis/issues/562).

The source flowcharts and their import steps are described in [EspoCRM integration → Flowcharts](espo-crm.md#flowcharts).

## Fixed identifiers

Repository CSVs have canonical IDs with no instance suffix. For a new adapted copy, append a stable two-character instance code using lowercase letters or digits. Use `ug`, for example, and choose a different code for a separate instance, even within the same country. These IDs fit [EspoCRM's default 17-character ID column](https://docs.espocrm.com/development/metadata/app-record-id/#length). The instance ID also appears in its flowchart URL, for example `#BpmnFlowchart/view/qfafeedbacksaveug`.

| Source CSV | Repository ID | Instance ID with `ug` |
|---|---|---|
| `Feedback_saving_flowchart.csv` | `qfafeedbacksave` | `qfafeedbacksaveug` |
| `Insight_creation_flowchart.csv` | `qfainsight` | `qfainsightug` |
| `Community_meeting_summary_flowchart.csv` | `qfameetingsum` | `qfameetingsumug` |
| `user-feedback-to-Langfuse.csv` | `qfalangfuserate` | `qfalangfuserateug` |

- Reserve two characters for the suffix when adding a repository flowchart: use at most 15 lowercase letters or digits for its canonical ID.
- Keep IDs stable across releases. When updating, use the instance ID from the current export, not the repository ID or a newly calculated one. The name is a label, not a match key.
- Already using a random or unsuffixed ID for an adapted flowchart? Keep it for in-place updates. To adopt a suffixed ID, follow the [one-time cutover](espo-crm.md#changing-a-flowchart-id) instead.

## Description format

Each adapted flowchart's Description has three parts, in this order:

1. One or two lines for people: which instance, which source commit, what is switched off.
2. The mapping, between the marker lines `QFA-MAPPING-BEGIN` and `QFA-MAPPING-END`:

   ```json
   {
     "format": "qfa-espo-flowchart-mapping/v1",
     "instance": "<instance name>",
     "instanceCode": "ug",
     "sourceFlowId": "qfafeedbacksave",
     "flow": "qfafeedbacksaveug",
     "sourceCommit": "<full commit SHA on main>",
     "schemaCheckedAt": "YYYY-MM-DD",
     "entities": {"CFeedbackData": "DehCase"},
     "fields": {"CFeedbackData.feedbackDescription": "feedbackdescription"},
     "features": {"summarize": true, "sensitivity": true, "coding": true},
     "deviations": ["no daily schedule"],
     "appSecrets": ["QFA_API_BASE_URL", "QFA_API_KEY"]
   }
   ```

   `sourceFlowId` identifies the repository flowchart; `flow` is the actual CSV `id` on the instance, even for an older unsuffixed copy. List only mapped names that differ and only App Secret **names**, never values.
3. A change log, newest first: date, source commit, what changed, open items. Keep the last ten entries.

The schema mapping is shared across flowcharts of one instance; the IDs and source revisions are per flowchart. Keep each export in the instance's Teams/SharePoint folder so you can recover its Description if it is edited or lost.

## Reading the schema

The agent only needs names, types, links and the options of the `auto*` status fields, never records.

### First choice: the 510 MCP extension

Install the `Mcp510` extension from `rodekruis/510DataArchitecture` on the instance (0.2.24 is the last version for EspoCRM below 10.1.1) and connect it in VS Code with a dedicated API user. That version only exposes `get_versions` and `get_metadata`.

- Give the API user a role without access to any entity.
- Ask only for the keys you need, for example `entityDefs.DehCase.fields` and `entityDefs.DehCase.links`. Do not fetch the full metadata, formulas or translations.
- Check the tool list on every connect. Newer versions add record, log and file tools; do not enable those for this work.
- Deactivate the API user (or rotate its key) when onboarding or an upgrade is done.

Why this is acceptable: metadata is sent to the AI model provider without being reviewed first, and enum options, labels, defaults or formulas *can* contain names. The instance already sends feedback text to an LLM through QFA, so its schema is a small extra exposure, and the limits above keep it to structure only. If an instance's schema is known to contain personal data in those places, use the manual fallback.

### Fallback: manual extract

When the MCP is not available, log in as an admin, open the browser console (F12) and run the snippet below, after editing the entity names. It copies only field types, `auto*` options and links to the clipboard; paste the result into the chat.

```js
Espo.Ajax.getRequest('Metadata').then(m => {
  const pick = e => {
    const d = m.entityDefs[e];
    return {
      fields: Object.fromEntries(Object.entries(d.fields).map(([k, f]) =>
        [k, {type: f.type, ...(k.startsWith('auto') && f.options ? {options: f.options} : {})}])),
      links: Object.fromEntries(Object.entries(d.links || {}).map(([k, l]) =>
        [k, {type: l.type, entity: l.entity, foreign: l.foreign}]))
    };
  };
  copy(JSON.stringify(Object.fromEntries(
    ['DehCase', 'CCodingLevel1', 'CCodingLevel2', 'CCodingLevel3'].map(e => [e, pick(e)])), null, 2));
});
```

Without console access, read the same information from **Administration → Entity Manager → entity → Fields / Relationships**.

### Always checked by hand

Neither method shows these:

- **Administration → App Secrets**: the names the flowcharts need exist.
- **Administration → Extensions**: Advanced Pack and the QFA extensions the flowcharts use are installed.
- **Administration → Scheduled Jobs**: jobs run; the zero-delay timer in the flowcharts needs cron or the daemon.

## Onboarding an instance

1. Agree with the instance owner on an instance code, the flowcharts and target entities, and which features are in scope.
2. Check the items in [Always checked by hand](#always-checked-by-hand).
3. Read the schema ([MCP](#first-choice-the-510-mcp-extension) or [manual](#fallback-manual-extract)) for the entities in scope.
4. The agent drafts the mapping and lists what is missing: fields, status options (including `human_review_required`), link types, secrets. Coding links must be many-to-one from the feedback entity, so many records can share a code. AI results go only to the `auto*` fields, never to human-managed fields such as `sensitive`.
5. The admin adds what is missing; repeat steps 3–4 until nothing is.
6. The agent adapts **all** in-scope flowcharts from the latest `main`: suffixed `id`, `isActive` `0`, and Description as above. Check that the IDs are not already in use before importing. Keep the source logic unchanged apart from documented adaptations.
7. Import with **Create Only**.
8. Test with synthetic records only: every branch, including the error and human-review paths.
9. Activate the flowcharts, export them, and save the export in the instance folder.
10. Deactivate the MCP API user.

## Upgrading after `main` changes

1. Export the instance's current flowcharts and save them in the instance folder. This is the agent's input and the rollback.
2. Give the agent the export and the target commit on `main`.
3. The agent reads the mapping from the Descriptions and lists what changed on `main` since `sourceCommit`, including new fields, options or secrets.
4. Recheck only what step 3 flagged, with the MCP or by hand.
5. The agent rebuilds the *previous* `sourceCommit` with the mapping and compares its target entity and diagram with the export. Review any differences before applying the upgrade.
6. The agent rebuilds each flowchart from the repository flowchart identified by `sourceFlowId`, using the actual `id` and name from the instance export. For older Descriptions, confirm the source CSV and record its canonical ID as `sourceFlowId`. Update the source revision, schema check date and change log. Leave `isActive`, owner, teams and category out of update CSVs to preserve their values.
7. Record which flowcharts are active, then deactivate those being updated. Wait for their running processes to finish; deactivation is not a way to cancel them. Pause incoming work during the maintenance window or track records that need processing afterwards.
8. Confirm the CSV IDs match the intended records, then import with **Create & Update**, matching by ID, not by name. Check that the import updated records without creating any. Temporarily activate only the flowcharts needed for controlled synthetic tests, check the error and human-review paths, then restore the recorded active states. Check for duplicate active versions and records missed during maintenance, and save the new export.

To roll back, deactivate the affected flowcharts, wait for running processes to finish, import the export from step 1 with **Create & Update**, and restore the recorded active states.

Tested: **Create & Update** preserves `isActive`, owner, teams and category when their columns are omitted. Use the deactivate-and-wait step rather than relying on how an import affects running processes.
