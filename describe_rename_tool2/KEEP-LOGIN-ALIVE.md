# Keeping the Google Drive login alive

rclone logs in to Google once and keeps a **refresh token**. Every hour it quietly swaps that for a new access token,
so a long job with many batches normally never asks you to log in again. When it does ask
("Google Drive login expired ... rclone config reconnect"), Google has cancelled the refresh token. These are the reasons,
most likely first.

## 1. Your Google Cloud app is in "Testing" mode  (the usual cause: it dies after exactly 7 days)

If you created your own OAuth client for rclone (you filled in `client_id` / `client_secret`), Google treats the app as
a test and **expires its logins after 7 days**.

Fix, once:
1. Open <https://console.cloud.google.com/> and pick the project you made for rclone.
2. Go to **APIs & Services -> OAuth consent screen** (newer console: **Google Auth Platform -> Audience**).
3. Under *Publishing status* press **Publish app** and confirm (status becomes **In production**).
   You do not need Google's verification for personal use.
4. Log in once more (page: **Setup -> Reconnect Google Drive**, or `rclone config reconnect Ddrive:`).
   Google will say "Google hasn't verified this app": press **Advanced -> Go to ... (unsafe) -> Allow**. That is your own app.

From then on the login does not expire after a week.

How to tell: in a terminal run `rclone config show Ddrive`. If `client_id` is filled in, you have your own app - this is
your case when the login died about 7 days after you last logged in.

## 2. Use your own client_id (recommended even if #1 is fine)

Without one, rclone shares a client with everybody and Google throttles it. Follow
<https://rclone.org/drive/#making-your-own-client-id>, put the id/secret into `rclone config` for your remote, then do step 1 above.

## 3. Other things that cancel a login

* The login was **not used for 6 months**.
* You removed rclone at <https://myaccount.google.com/permissions>.
* You logged in more than about **100 times** with the same client (Google then cancels the oldest). Do not reconnect
  "just to be safe".
* A Google Workspace admin set a **session length** limit for Google Cloud apps. Ask your admin to exempt rclone.
* Two copies of the rclone config (two computers) each refreshing the same login can confuse Google. Use one machine
  per login, or make a separate login per machine.

## What this tool does when the login dies

It stops the batch immediately, says so, and keeps everything: images already finished stay finished, and an image
whose description was already written but not yet renamed is finished first when you run again. After reconnecting,
just press Start again.
