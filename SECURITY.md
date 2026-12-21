# Reporting a security problem

Please report security problems privately, not in a public issue.

Email **security@referralfinderx.com** with:

- what you found and where (file, route or setting)
- how to reproduce it
- what someone could do with it

You will get a reply when the report has been read. This project is shared as it is, with no support promise, so there is no fixed time for a fix. Please give a reasonable time before you share the problem publicly.

## What is in scope

- The code in this repository: the API, its admin command, its database schema and its mail templates.

## What is not

- Deployments run by other people. Report those to whoever runs them.
- The web app, which lives in its own repository, [referralfinderx-app](https://github.com/WillBerchtold/referralfinderx-app).
- The sign-in provider, the mail service or the database server a deployment chooses. Report those to their makers.
- Problems that need a person to already control the server, its settings or its database.

## Supported versions

The newest release and the latest commit on the main branch. Older releases get no fixes: `./setup update` moves an installation to the newest one.
