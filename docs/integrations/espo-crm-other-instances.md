# Using QFA flowcharts on other EspoCRM instances

Some instances (for example a National Society's CFM) store feedback in an entity with different entity and field names, such as `DehCase` instead of `CFeedbackData`. The QFA logic stays the same: an agent adapts the flowcharts from `main` to each instance's names. Every adapted flowchart carries its own mapping and history in its **Description**, so a later upgrade can be repeated without remapping by hand. Background: [#562](https://github.com/rodekruis/qualitative-feedback-analysis/issues/562).

The source flowcharts and their import steps are described in [EspoCRM integration → Flowcharts](espo-crm.md#flowcharts).

## Fixed identifiers

An instance flowchart is updated by importing it with **Create & Update**, which matches on `id`. Every adapted flowchart therefore uses a fixed, readable `id`. It is the same in every instance (ids only need to be unique within one instance) and it also appears in the URL (`#BpmnFlowchart/view/qfafeedbacksave`).

| Source CSV | `id` | Name |
|---|---|---|
| `Feedback_saving_flowchart.csv` | `qfafeedbacksave` | QFA Feedback saving |
| `Insight_creation_flowchart.csv` | `qfainsight` | QFA Insight creation |
| `Community_meeting_summary_flowchart.csv` | `qfameetingsum` | QFA Community meeting summary |
| `user-feedback-to-Langfuse.csv` | `qfalangfuserate` | QFA User rating to Langfuse |

- Never change or reuse these ids. A new flowchart gets a new id: lowercase letters and digits, at most 17 characters.
- Keep the version and instance out of the `id` and the name; they go in the Description.
- A flowchart that was imported earlier with a random id is moved once: export the old flowchart, import the fixed-id copy as inactive, deactivate the old one, wait for its running processes to finish, then test and activate the new one. Keep the old flowchart inactive for rollback until the new one is accepted.

## Description format

Each adapted flowchart's Description has three parts, in this order:

1. One or two lines for people: which instance, which source commit, what is switched off.
2. The mapping, between the marker lines `QFA-MAPPING-BEGIN` and `QFA-MAPPING-END`:

   ```json
   {
     "format": "qfa-espo-flowchart-mapping/v1",
     "instance": "<instance name>",
     "flow": "qfafeedbacksave",
     "sourceCommit": "<full commit SHA on main>",
     "schemaCheckedAt": "YYYY-MM-DD",
     "entities": {"CFeedbackData": "DehCase"},
     "fields": {"CFeedbackData.feedbackDescription": "feedbackdescription"},
     "features": {"summarize": true, "sensitivity": true, "coding": true},
     "deviations": ["no daily schedule"],
     "appSecrets": ["QFA_API_BASE_URL", "QFA_API_KEY"]
   }
   ```

   List only names that differ, and only App Secret **names**, never values.
3. A change log, newest first: date, source commit, what changed, open items. Keep the last ten entries.

The mapping is the same in every flowchart of one instance. A copy of each export lives in the instance's folder in Teams/SharePoint (see [Upgrading](#upgrading-after-main-changes), step 1), so a Description that is edited or lost in EspoCRM can be recovered.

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

1. Agree with the instance owner which flowcharts, which entity per flowchart, and which features are in scope.
2. Check the items in [Always checked by hand](#always-checked-by-hand).
3. Read the schema ([MCP](#first-choice-the-510-mcp-extension) or [manual](#fallback-manual-extract)) for the entities in scope.
4. The agent drafts the mapping and lists what is missing: fields, status options (including `human_review_required`), link types, secrets. Coding links must be many-to-one from the feedback entity, so many records can share a code. AI results go only to the `auto*` fields, never to human-managed fields such as `sensitive`.
5. The admin adds what is missing; repeat steps 3–4 until nothing is.
6. The agent adapts **all** in-scope flowcharts from the latest `main`: fixed `id` and name, `isActive` `0`, Description as above. It changes only the mapped names, not the logic.
7. Import with **Create Only**.
8. Test with synthetic records only: every branch, including the error and human-review paths.
9. Activate the flowcharts, export them, and save the export in the instance folder.
10. Deactivate the MCP API user.

## Upgrading after `main` changes

1. Export the instance's current flowcharts and save them in the instance folder. This is the agent's input and the rollback.
2. Give the agent the export and the target commit on `main`.
3. The agent reads the mapping from the Descriptions and lists what changed on `main` since `sourceCommit`, including new fields, options or secrets.
4. Recheck only what step 3 flagged, with the MCP or by hand.
5. The agent rebuilds the *previous* `sourceCommit` with the mapping and compares it with the export. Every difference is a local edit: decide to keep or drop it; the agent does not drop it silently.
6. The agent rebuilds each flowchart with the same `id` and name, updates `sourceCommit` and `schemaCheckedAt`, and adds a change log entry. Leave `isActive`, owner, teams and category out of update CSVs to preserve their values.
7. Record which flowcharts are active, then deactivate those being updated. Wait for their running processes to finish; deactivation is not a way to cancel them. Pause incoming work during the maintenance window or track records that need processing afterwards.
8. Import with **Create & Update**. Temporarily activate only the flowcharts needed for controlled synthetic tests, check the error and human-review paths, then restore the recorded active states. Check for duplicate active versions and records missed during maintenance, and save the new export.

To roll back, deactivate the affected flowcharts, wait for running processes to finish, import the export from step 1 with **Create & Update**, and restore the recorded active states.

The Uganda administrator confirmed that **Create & Update** preserves `isActive`, owner, teams and category when their columns are omitted. Use the deactivate-and-wait step rather than relying on how an import affects running processes.
