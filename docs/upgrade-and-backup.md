# Upgrades and backups

An installation made with `./setup install` uses `./setup backup`, `./setup restore` and `./setup update`, which do
these steps for you ([set-up-your-clinic.md](set-up-your-clinic.md#keeping-it-healthy)). Taking the data out is the
same for everyone; the rest of this page is for an installation run by hand.

## Taking the data out

**The offices, as a spreadsheet:** a Master opens **Master settings > Load a spreadsheet** and presses **Download
your list**. The CSV file has every open office with its street, phone, fax, website, doctors and insurance answers,
and any ReferralFinderX can load it again. It is not a backup: [list-import.md](list-import.md#your-own-list-downloaded)
says what it leaves out.

**Everything:** every backup is an ordinary PostgreSQL dump, which `pg_restore` reads without ReferralFinderX.

To take the offices out without the app, closed ones too, run this on a `./setup` server (by hand, run the same
`psql` command on your own database). This file is for reading, not for loading back:

```sh
docker exec referralfinderx-db-1 psql -U rfx -d rfx --csv -c "
SELECT o.provider_name AS office, o.specialty, o.subspecialty, o.address_line AS street, o.location AS town, t.state,
  o.postal_code AS zip, o.phone, o.fax, o.website, o.new_patients,
  (SELECT string_agg(p.name, '; ' ORDER BY p.name) FROM office_insurance_status s
   JOIN insurance_plans p ON p.id = s.plan_id
   WHERE s.office_id = o.id AND s.status = 'accepted') AS insurance,
  o.is_closed AS closed
FROM offices o LEFT JOIN towns t ON t.id = o.town_id ORDER BY 1" > offices.csv
```

**Export these results** on the search page is for one search: the results on the screen (up to 100 offices in the
list, 1,000 with the map open), without their fax numbers or streets.

## Back up first

The directory, the accounts and the logs all live in one Postgres database. Back it up on a schedule, and always
right before an upgrade.

```sh
pg_dump --format=custom --file=referralfinderx-$(date +%Y%m%d).dump "$DATABASE_URL"
```

- Keep the copies where the API's own database credentials cannot reach or delete them.
- A dump holds every organization's data, including the Logs. Store it, and delete old ones, as you would the
  database itself. It also keeps any text the patient-information sweep cleared after the dump was taken, until
  the dump is deleted (`docs/patient-information.md`).
- Test a restore into an empty database before you depend on the backups:

  ```sh
  createdb referralfinderx_restore_test
  pg_restore --no-owner --dbname=referralfinderx_restore_test referralfinderx-20270101.dump
  DATABASE_URL=postgresql://.../referralfinderx_restore_test python -m app.admin db status
  ```

  `db status` should say the database is at the revision the code expects.

If your database host takes its own backups, check how far back you can restore and how long a restore takes.

For a SQLite file on your own machine, stop the API and copy the file.

## Undo inside the app

Backups are for disasters. For an ordinary mistake, the app keeps undo points: each catalog change and each bulk
directory change (a seed, a merge, a rename) takes a snapshot first, kept for 7 days. A Master restores one from
the app, or with `POST /snapshots/{id}/restore`.

## Upgrading

1. Read what changed since your version (`git log` between the two commits).
2. Back up the database (above).
3. Get the new code and install its packages, from the lock:

   ```sh
   git pull
   pip install -r requirements.lock
   ```

4. See what the schema needs, then apply it:

   ```sh
   python -m app.admin db status
   python -m app.admin db upgrade
   ```

   Every pending revision runs in one transaction. If one fails, the database is left as it was, and the command
   says why. Then bring the shared reference data to this version (below). The same command adds the Census number
   to a stored town that lacks it, when only one town of its state carries the name:

   ```sh
   python -m app.admin db upgrade-reference --apply
   ```

5. Start the new version. It refuses to start unless the database is at exactly the revision its code expects,
   so an old process cannot run against a newer schema, and a new process cannot run before `db upgrade`.

Run `db upgrade` with the new code before starting the new processes, and stop the old processes before or right
after; an old process that restarts after the upgrade refuses to start. The runner also refuses to touch a
database that records a revision its code does not know, which happens if you go back to older code after an
upgrade: restore the backup instead.

## The shared reference data

`python -m app.admin db load-reference` loads each reference set (the insurance tree, the geography and its town
centers) when it is absent and skips it when the same version is already loaded. `db upgrade-reference --apply`
moves a database that holds an older version of a set to this release's (a dry run without `--apply` prints the
same lines). When the new insurance list drops an insurer or a line a clinic uses, the clinic's plan moves to the
line the list names as its successor (a renamed or merged insurer), or else stays in the clinic's list as its own
plan, no longer linked to the shared list, with every office answer it showed kept on it; the command prints how
many plans and answers went each way. A move that fails part way changes nothing. A new version of a set in a later release comes with
its own schema revision, which `db upgrade` applies; `load-reference` refuses to swap versions on its own.

## Going back

The schema has no downgrade. To go back to an earlier version after `db upgrade`, restore the backup you took in
step 2 and deploy the earlier code.
