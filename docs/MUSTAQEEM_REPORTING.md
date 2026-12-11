# Operator handoff for the Mustaqeem reporting integration

This release reuses the RPL FastAPI, psycopg2 connection configuration, organization roles, team scopes and existing PostgreSQL tables. It adds no database migrations. Mustaqeem uses HTTPS and keeps no Neon credentials. The only organization in an enabled Dashboard database must be Ressichem, since the legacy fact tables have team and salesperson names and no company discriminator.

## Read-only endpoints

The prefix is `/api/v1/business-intelligence`. Send `company=RESSICHEM` and the dedicated key in the existing `x-boss-agent-key` header. Each request checks the active configured RPL account and its current permissions. Wrong-company, inactive, unauthorized and out-of-scope requests fail. Reporting SQL uses a read-only repeatable-read transaction with a statement timeout.

| Endpoint | Filters and evidence |
| --- | --- |
| `GET /salespeople` | Existing user IDs, authorized teams, historical membership and optional literal partial-name search through `q`. Unfiltered results return `complete: true`. A filtered result does not certify directory completeness. |
| `GET /salesperson-activity` | `salesperson_id` for one contract result or comma-separated `salesperson_ids` for up to eight. `metric` is `sales`, `visits`, `activities` or `followups`. |
| `GET /team-performance` | Same metrics, independently reported per team. Use optional `team_ids` to choose up to 32 authorized teams. |
| `GET /monthly-targets` | Required `team_id` and `month=YYYY-MM`. Reads explicit targets and compares them with verified progress for the targeted salespersons. Month-to-date progress is labeled separately from full-month performance. |
| `GET /catalog` | `kind=customers\|products`, optional partial-name `q`, and `limit` up to 100. Returns IDs, names and product categories referenced by authorized teams. |

Date reports accept both `from` and `to` as inclusive dates, or one `month=YYYY-MM` or `year=YYYY`. Current month and year shortcuts end today in Pakistan. A single day uses equal boundaries. Visits follow RPL's completed-visit rule. Activities count meeting-log records on their meeting date, including plans. Follow-ups count open next-meeting records by the scheduled next date. All three aggregate distinct stored record IDs. The routes return counts and safe catalog fields. They expose no notes, contact channels or credentials.

## Coverage and units

A data owner must certify the source coverage and stored quantity units before enabling figures. Sales rows have a single legacy quantity field, and the frontend labels it in different ways. The API therefore uses an explicit per-team unit and never derives KG from bags or bags from KG. If stored units are mixed within a team's certified period, withhold that period until the source can identify units per record. A date-wise import can contribute on its recorded day. A monthly row uses a placeholder date and contributes only when its full month fits the query. Legacy rows without provenance are treated as monthly unless the data owner has independently verified the dates. A period with overlapping monthly and daily imports requires explicit reconciliation before enabling `mixed_granularity_reconciled`. Certified empty periods report zero, while unavailable or ambiguous periods omit the numeric results.

Salesperson history is resolved by immutable `users.id`; the username stored on a historical row is a display snapshot and may differ after a rename. Every day in a requested person-level period must still have exactly one authorized effective-dated team assignment. Missing, overlapping or out-of-scope history remains unavailable. The API never substitutes the current team for missing historical membership. Visit totals reuse the Dashboard's existing completed-visit predicate: future plans do not count unless the record was entered after its meeting date in Pakistan time. Activities and follow-ups keep their separate date and status rules.

Unavailable reports include one fixed `coverage_reason` code for sanitized operator diagnosis: `membership_history_incomplete`, `coverage_not_certified`, or `sales_provenance_or_unit_unverified`. These codes contain no row details or business figures and do not change the no-totals rule.

Example coverage file using synthetic team ID 17

```json
{
  "teams": {
    "17": {
      "sales": {
        "closed_windows": [["2025-01-01", "2025-12-31"]],
        "quantity_unit": "bags",
        "legacy_date_verified": false,
        "pkr_verified": false
      },
      "visits": {"closed_windows": [["2025-01-01", "2025-12-31"]]},
      "activities": {"closed_windows": [["2025-01-01", "2025-12-31"]]},
      "followups": {"closed_windows": [["2025-01-01", "2025-12-31"]]}
    }
  }
}
```

Use `KG` for a separately certified KG team. Set `pkr_verified` only if money was captured for the entire configured scope. Recertify coverage when prior imports are changed or reconciled. `data_as_of` reflects when the PostgreSQL read snapshot was taken. It is not a claim that the upstream source imported data at that time.

## Portainer on the NAS

1. In an isolated Portainer stack, use the tested RPL revision with a synthetic PostgreSQL database and separate test credentials. Run the authentication, coverage and both-application smoke tests before changing the existing stack.
2. Record the existing approved image digest or build revision and protected stack settings for rollback. Build the tested source into an immutable image through the existing trusted build pipeline. Use a private operator-approved image transfer and keep automatic stack updates off during the controlled cutover.
3. Preserve the current RPL database configuration and protected TLS ingress. Restrict the new reporting path to the authorized Mustaqeem network or reverse-proxy policy. Avoid request-header logging and additional published ports.
4. Set `RPL_BI_USER_ID` to the approved active RPL account ID with the narrowest required report and team permissions. Mount the dedicated reporting key and approved coverage file read-only at fixed paths. Set `RPL_BI_KEY_FILE` and `RPL_BI_COVERAGE_FILE` to those container paths. Give the process read access and keep both files private, such as mode `0440` with the correct container group. Keep the legacy Boss key unchanged.
5. After operator approval, update the existing stack with the pinned RPL image. Verify an authorized structured query, a denied wrong-company query and existing Dashboard functionality. Keep Mustaqeem structured reporting disabled until these checks pass. [Portainer stack editing](https://docs.portainer.io/user/docker/stacks/edit)
6. Configure Mustaqeem with the existing protected Dashboard HTTPS origin, the new key in a service-account-owned `0600` file, `SALES_STRUCTURED_KEY_FILE` pointing to that file, and `SALES_STRUCTURED_API=1`. Follow the Mustaqeem release runbook for its own approval and service cutover.
7. If verification fails, first disable Mustaqeem structured reporting through its existing release procedure, then restore the previous RPL image and stack configuration. The reporting release requires no schema rollback. Remove or revoke the dedicated key if the integration is withdrawn.

For the isolated synthetic stack, keep its PostgreSQL data directory on a named Portainer volume that is not declared `external: true` unless that volume was created first. Recreating the database container with the same stack and volume preserves synthetic records. Update the stack with the existing volume name and do not use a volume-removing cleanup operation. Keep the synthetic stack and its credentials separate from the production stack and Neon configuration.

## ARM-compatible frontend and dependency lock

The frontend build is pinned to Vite `6.4.6` and `@vitejs/plugin-react` `4.7.0`, using Rollup rather than Vite 8's Rolldown toolchain. The lockfile includes the Linux ARM64 Rollup and esbuild optional packages. jsPDF and autotable are pinned to patched compatible releases. Use `npm ci`, `npm audit --audit-level=low`, and `npm run build:check` for the release gate. The verified lockfile audit has zero advisories. Build on the target ARM64 runtime or on a trusted ARM64 builder before importing the image into Portainer.

Keep production credentials out of source, images, repositories, Compose examples and verification output. This handoff does not authorize publishing an image, pushing to GitHub or redeploying the NAS.
