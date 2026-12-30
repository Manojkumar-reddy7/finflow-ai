# Deploying FinFlow AI

This guide puts the app on [Streamlit Community Cloud](https://share.streamlit.io), with its data in a PostgreSQL database at [Supabase](https://supabase.com). Both have a free plan.

> **Before you start.** The app has no login. In a public copy, every visitor sees all saved invoices and can use up your Gemini quota. Use fictional documents only, or limit who can open the app (step 5).

## Why PostgreSQL

Locally, the app saves its data in a SQLite file. On Streamlit Community Cloud, do not rely on such a file: the app is put to sleep after 12 hours without visitors and can be restarted or moved, and files it wrote can then be gone. Without `DATABASE_URL` the app still works there, but its history is temporary and duplicates may no longer be recognised. The sidebar shows which storage is in use.

## 1. Create the database

1. Sign in to Supabase and create a project. Choose a region in the United States, because Streamlit runs its apps there. Save the database password in a password manager.
2. Click **Connect** at the top of the project page and copy the **Session pooler** address. It ends in `:5432/postgres`. The direct connection does not work here, because it needs IPv6 on the free plan.
3. Replace `[YOUR-DATABASE-PASSWORD]` in the address with your password, without the brackets. Characters such as `@`, `#`, `/` or `?` in the password must be percent-encoded (`@` becomes `%40`). A password of only letters and digits avoids this.

The app creates its tables itself, in a separate schema named `finflow`. Connections are always encrypted, and the tables are not reachable through Supabase's web API.

A free Supabase project is paused after a week without activity. The app then shows an error and approves nothing until you resume the project in the Supabase dashboard.

## 2. Put the code on GitHub

Create an empty repository at <https://github.com/new>, without a README. Then, in the project folder:

```powershell
git init -b main
git add .
git status
```

Check the list. It must **not** contain `.env`, `.venv`, `secrets.toml`, a `.db` file or any real document. Then:

```powershell
git commit -m "FinFlow AI"
git remote add origin https://github.com/YOUR-NAME/YOUR-REPOSITORY.git
git push -u origin main
```

Git writes your name and email address into every commit, where everyone can see them. To hide the address, use the one from GitHub's **Settings > Emails > Keep my email addresses private**:

```powershell
git config user.email "YOUR-NUMBER+YOUR-NAME@users.noreply.github.com"
```

Do this before the commit.

## 3. Deploy

1. Sign in at <https://share.streamlit.io> with GitHub, and allow access to the repository.
2. Click **Create app** in the upper right, then **Yup, I have an app**.
3. Fill in the repository, the branch `main` and the main file path `app.py`. You can also choose the address of the app.
4. Open **Advanced settings**. Choose Python **3.12**, and paste your secrets (see below). Click **Save**.
5. Deploy. The first start takes a few minutes. The address of the app is shown in the browser.

### Secrets

Use the lines from [`.streamlit/secrets.toml.example`](../.streamlit/secrets.toml.example) with your own values. The quotation marks are needed.

| Name | Needed | Meaning |
| --- | --- | --- |
| `GEMINI_API_KEY` | Yes | Your key from [Google AI Studio](https://aistudio.google.com/apikey) |
| `DATABASE_URL` | For lasting data | The address from step 1 |
| `FINFLOW_TIMEZONE` | Recommended | For example `Asia/Kolkata`. Without it, days follow the server's clock, so an invoice dated today in India can seem to be dated in the future |
| `GEMINI_MODEL` | No | Another Gemini model |

To change them later, open the app's settings and then **Secrets**. Secrets never belong in the repository.

## 4. Move existing local data (optional)

Put `DATABASE_URL` in your local `.env`, and run:

```powershell
python -m database.migrate_to_postgres
```

This copies all local runs that are not in PostgreSQL yet. The SQLite file is only read. Remove `DATABASE_URL` from `.env` afterwards to work locally again; otherwise your local app uses the online data.

## 5. Check the result

- [ ] The app opens in a private browser window, and the sidebar says **Storage: PostgreSQL**.
- [ ] `sample_invoice.pdf` with `sample_po.xlsx` is **Approved**.
- [ ] The same files again are **Rejected** as a duplicate.
- [ ] `sample_invoice_with_differences.pdf` with the same PO is **Rejected**, with clear reasons.
- [ ] The dashboard shows two invoices and three runs.
- [ ] Both CSV reports download and open.
- [ ] After **Reboot app**, the history is still there.
- [ ] No key, password or address of the database is visible in the app or under **Manage app** (the logs).

To limit who can open the app, go to the app's settings, **Sharing**, and choose **Only specific people can view this app**.

## If something goes wrong

| Message | What to do |
| --- | --- |
| No Gemini API key is set | Add `GEMINI_API_KEY` to the secrets |
| Gemini rejected the API key | Check the key for missing characters |
| The database could not be reached | Check that the Supabase project is not paused, that you used the **Session pooler** address, and that the password is encoded |
| Storage: local file | `DATABASE_URL` is missing from the secrets |
