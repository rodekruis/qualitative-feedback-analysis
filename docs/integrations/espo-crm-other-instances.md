# Using QFA flowcharts on other EspoCRM instances

Some instances (for example a National Society's CFM) store feedback in an entity with different entity and field names, such as `DehCase` instead of `CFeedbackData`. The QFA logic stays the same: an agent adapts the flowcharts from `main` to each instance's names. Every adapted flowchart carries its own mapping and history in its **Description**, so a later upgrade can be repeated without remapping by hand. Background: [#562](https://github.com/rodekruis/qualitative-feedback-analysis/issues/562).

The source flowcharts and their import steps are described in [EspoCRM integration → Flowcharts](espo-crm.md#flowcharts).

## Choose the instance role first

- **Authoring (Dev2):** keep the existing repository flows and their live IDs. Compare the target, start events and diagram elements by ID with `main`. Review formula or routing differences before exporting. Run the [synthetic checks](#synthetic-checks) on the existing flows with permission. Do not import suffixed copies or switch off the originals. This tests runtime behaviour, not CSV import.
- **Destination:** follow [Onboarding an instance](#onboarding-an-instance) for a first install. If the same automation already exists, [upgrade it](#upgrading-after-main-changes) or [change its ID](espo-crm.md#changing-a-flowchart-id) instead. Check active triggers, not just IDs, to avoid duplicate calls.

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
     "appSecrets": ["QFA_API_BASE_URL", "QFA_API_KEY", "QFA_SENSITIVE_CONFIDENCE_THRESHOLD", "QFA_CODING_WEIGHTED_THRESHOLD", "QFA_CODING_DEEPEST_THRESHOLD"]
   }
   ```

   `sourceFlowId` identifies the repository flowchart; `flow` is the actual CSV `id` on the instance, even for an older unsuffixed copy. List only mapped names that differ and only App Secret **names**, never values.
3. A change log, newest first: date, source commit, what changed, open items. Keep the last ten entries.

The schema mapping is shared across flowcharts of one instance; the IDs and source revisions are per flowchart. Keep each export in the instance's Teams/SharePoint folder so you can recover its Description if it is edited or lost.

## Reading the schema

Mapping needs field names, types, links and status options, not case records. Runtime tests require separate approval and access to synthetic records only.

### First choice: the 510 MCP extension

Connect a compatible `Mcp510` extension from `rodekruis/510DataArchitecture` in VS Code. Check the tools actually exposed, not just the version. Use only `get_versions` and `get_metadata` for mapping.

- Give the API user a role without access to any entity.
- Ask only for the keys you need, for example `entityDefs.DehCase.fields` and `entityDefs.DehCase.links`. Do not fetch the full metadata, formulas or translations.
- Do not use record, file, log or write tools to discover the schema. An MCP automation write is not a CSV import and may deactivate a live flow.
- Deactivate the API user (or rotate its key) when onboarding or an upgrade is done.

Metadata goes to the agent's model provider. QFA use alone does not grant permission to share it. If labels, options or defaults could contain personal data, review a manual extract before sharing it.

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
    ['CFeedbackData', 'CInsight', 'CCommunityMeetingData',
      'CCodingLevel1', 'CCodingLevel2', 'CCodingLevel3'].map(e => [e, pick(e)])), null, 2));
});
```

Without console access, read the same information from **Administration → Entity Manager → entity → Fields / Relationships**.

### Check prerequisites

- **Missing entities:** if the instance has no Insight, coding framework, community meeting or admin level entities, install the packages from the [template repository](https://github.com/rodekruis/espocrm-template-feedback-management/blob/main/guides/onboarding.md) and connect them to its feedback entity. They are maintained there, not here.
- **Administration → Extensions** or `get_versions`: check Advanced Pack. Verify the required schema even if fields were created manually rather than installed by an extension.
- **Administration → App Secrets**: check the [required names for each enabled flow](espo-crm.md#authentication) and the intended environment locally. Never paste values into the chat. MCP may block App Secrets and mask HTTP headers; do not copy masked headers into CSVs.
- **Administration → Scheduled Jobs**: check the runner. If MCP blocks this screen's data, a synthetic save that completes after the zero-delay timer demonstrates that the worker ran, not that its schedule is correctly configured.

## Field configuration handover

For every onboarding and upgrade, give the admin a list by entity: **already configured**, **change existing** or **add**. For each addition or change, include:

- Internal name, display label and copy-ready tooltip text.
- Current and proposed type, default, required, read-only, read-only after creation and audit settings. Include relevant limits, array storage, enum keys, labels and colours, or link target and direction.
- Visibility and conditional requirements, suggested layout panel and position, and a form check. For example, verify that a meeting-only Insight can be saved without feedback.

Separate activation blockers from optional improvements. Mark unverified settings and distinguish observed values from recommendations. Confirm local defaults with the admin rather than copying them from another instance.

## Delivery format

Keep the repository CSVs separate. Deliver **one combined UTF-8 CSV per instance and import mode**, with one header and one row per flowchart. Never mix new flows and updates: they need different columns and import settings.

- New flows: `id,name,description,targetType,data,isActive,eventStartIdList,eventStartAllIdList`. Set `isActive` to `0` on every row.
- Updates: use the same columns except `isActive`. Omit ownership, team, category and audit columns in both modes.
- Use a CSV writer, not line concatenation. Read the file back and check the expected row count, unique IDs, Description mappings, JSON diagrams and start events. If an import partly succeeds, reconcile the results by ID and retry only missing or failed rows.

## Onboarding an instance

1. Agree with the instance owner on an instance code, the flowcharts and target entities, and which features are in scope.
2. [Check prerequisites](#check-prerequisites) with the admin.
3. Read the schema ([MCP](#first-choice-the-510-mcp-extension) or [manual](#fallback-manual-extract)) for the entities in scope.
4. Check each enabled flow's inputs, outputs, error fields and links. Include `human_review_required` on feedback status fields and `queued` on `autoInsightStatus`. Coding needs many-to-one links from feedback to shared codes. Keep `autoSensitive` separate from the human-managed `sensitive` flag.
5. Give the admin the [field configuration handover](#field-configuration-handover). Recheck changes until the required settings are in place.
6. The agent adapts **all** in-scope flowcharts from the latest `main`: suffixed `id`, `isActive` `0`, and Description as above. Check that the IDs are not already in use before importing. Keep the source logic unchanged apart from documented adaptations.
7. In **Import → Flowcharts**, preview the [combined CSV](#delivery-format) with **Create Only**. Map `id` to ID. Verify each target, diagram, Description and inactive flag. Run once and check one creation per flowchart (four for the full set), no errors and no updates.
8. Open each imported diagram. Check its ID, start events, background timer and Description mapping. Compare **all active flows** on the same entity and trigger, including test copies with different names or IDs. Resolve overlapping actions with the owner before testing; leave unrelated automation alone. Pause normal traffic and temporarily activate only the flows under test. On failure deactivate the test copies and restore the previous state.
9. Enable only the accepted flows. Export all fields, verify the IDs and mappings, and save the export privately. For an update rehearsal, follow the upgrade steps with the same IDs; expect one update per flow and zero creations.
10. Deactivate the dedicated onboarding API user when finished.

## Synthetic checks

Use a unique test label and keep the generated record IDs for verification and cleanup. Never select all feedback. Wait for background jobs and check outputs as well as process status.

| Flow | Test and expected result |
|---|---|
| Feedback | Request summary, sensitivity and coding on a synthetic comment. Check title, summary, sensitivity and coding or review status. On empty feedback request only sensitivity: expect `human_review_required`, with other operations still `not_requested`. |
| Meeting | Request a summary of synthetic meeting notes. Check the generated title and summary. |
| Insight | Link only the new test records. Try feedback-only analysis, meeting-only summary and mixed summary. Check feedback/meeting counts `1/0`, `0/1`, `1/1`, output, request ID and cited links. A summary linked only to blank feedback should fail with `422` and counts `0/0`. |
| Rating | Rate a completed test insight. Check the rating process and error fields, then verify `user_quality_score` on the matching trace in the intended Langfuse project. A finished process alone does not prove delivery. |

## Upgrading after `main` changes

1. Export the instance's current flowcharts and save them in the instance folder. This is the agent's input and the rollback.
2. Give the agent the export and the target commit on `main`.
3. The agent reads the mapping from the Descriptions and lists what changed on `main` since `sourceCommit`, including new fields, options or secrets.
4. Recheck what step 3 flagged, with the MCP or by hand. Include the [field configuration handover](#field-configuration-handover) for any schema changes.
5. The agent rebuilds the *previous* `sourceCommit` with the mapping and compares its target entity and diagram with the export. Compare the `data` diagrams as parsed JSON, not as text: Espo exports can format equivalent JSON differently. Review any structural differences before applying the upgrade.
6. The agent rebuilds each flowchart from the repository flowchart identified by `sourceFlowId`, using the actual `id` and name from the instance export. For older Descriptions, confirm the source CSV and record its canonical ID as `sourceFlowId`. Update the source revision, schema check date and change log. Leave `isActive`, owner, teams and category out of update CSVs to preserve their values.
7. Record which flowcharts are active, then deactivate those being updated. Wait for their running processes to finish; deactivation is not a way to cancel them. Pause incoming work during the maintenance window or track records that need processing afterwards.
8. Confirm the [combined update CSV](#delivery-format) IDs match the intended records, then import once with **Create & Update**, matching by ID, not by name. Expect one update per row, no creations and no errors. Temporarily activate only the flowcharts needed for controlled synthetic tests, check the error and human-review paths, then restore the recorded active states. Check for duplicate active versions and records missed during maintenance, and save the new export.

To roll back, deactivate the affected flowcharts, wait for running processes to finish, import the export from step 1 with **Create & Update**, and restore the recorded active states.

Tested: **Create & Update** preserves `isActive`, owner, teams and category when their columns are omitted. Use the deactivate-and-wait step rather than relying on how an import affects running processes.
