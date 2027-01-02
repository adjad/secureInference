# Local Inference — User Guide

Welcome! This guide explains how to use the Local Inference app on your Mac.
It is written for everyday users — no technical background needed.

## What this app does

Local Inference lets you chat with an AI model that runs **on your own home
computer**, not on the internet. Your Mac sends your messages through a secure,
private connection to the home computer, and the answers come back the same way.

- **Your conversations stay private.** They never go to a cloud AI service.
- **No account is needed.** There is nothing to sign up for.
- **It works only when the home computer is on.** If the home computer is off
  or asleep, the app cannot connect.

## What you need before you start

Ask whoever set up the home computer for these three things:

1. **The app** — a file called `LocalInference.app` (or a download link for it).
2. **Your identity folder** — a folder containing your private connection
   certificates. It has a name like `pqc-client`. Keep it private: do not
   share it with anyone. If it arrives as a zip file, a helper can install
   it safely with `macos/setup-client.sh` from this project (it checks the
   contents and sets the right privacy permissions for you).
3. **Your key** — a long code used to prove it is you. Treat it like a
   password: do not share it.

You will also need the home computer's **Tailscale address** — a number like
`100.70.136.82`. This is the address your Mac uses to reach the home computer.

## Getting the app onto your Mac

1. Download the app from the link you were given.
2. Unzip it if it arrives as a zip file. You should end up with a single item
   called `LocalInference.app`.
3. Move it to your Applications folder if you like (optional).
4. The first time you open it, macOS may say the app is from an unidentified
   developer. This is normal — the app is signed for personal use, not sold
   through the App Store. To open it, **right-click (or Control-click) the app
   and choose Open**, then confirm. After that, you can open it normally by
   double-clicking.

If macOS still refuses to open it, a helper person can run this command in
Terminal, replacing the path with where you put the app:

```sh
xattr -dr com.apple.quarantine /path/to/LocalInference.app
```

## Setting up for the first time

1. Open the app. You will see a form asking for a few details.
2. Fill in the fields:
   - **PQC server** — the home computer's Tailscale address (for example,
     `100.70.136.82`).
   - **Identity directory** — click **Choose…** and pick your identity
     folder. You do not need to type the path. (Typing it still works if
     you prefer: it must start with `/`, for example
     `/Users/yourname/pqc-client`.)
   - **PQC TLS port** and **Local proxy port** — leave these alone unless
     someone told you to change them. The defaults are `8766` and `18766`.
   - **Client API key** — paste your key exactly as given.
3. Click **Connect**.

If everything is correct, the app will load a list of available AI models and
show **Connected locally**. If it does not connect, see
[Something went wrong](#something-went-wrong) below.

### Saving your key (optional)

Click **Save key in Keychain** if you want the app to remember your key on
this Mac. It is stored safely in macOS Keychain, only on this Mac, and only
because you asked. If you never click it, your key is remembered only while
the app is open.

## Chatting

1. Pick a model from the **Model** menu at the top.
2. Type your message in the box at the bottom and click **Send**.
3. The answer streams in word by word. You can click **Stop** to stop it early.
4. **Clear conversation** starts fresh.

## The menu-bar widget

After connecting, look at the top-right corner of your screen for a small
circle icon. Click it to see a summary: which model is loaded, whether you
are connected, and how busy the home computer is. Click **Details** to see
more numbers. It updates on its own every few seconds.

## Disconnecting

Click **Disconnect** when you are done. The app stops its secure connection
and clears the conversation from memory. If you saved your key in Keychain,
it will be filled in again next time you open the app — that is expected.

## Downloading new models (advanced — usually done by your helper)

The **Downloads** screen is for adding new AI models to the home computer.
It only works if the person who set up the home computer has approved the
download source in advance. When it is set up:

1. Enter the download address and the SHA-256 fingerprint (a long code that
   proves the file is genuine). Both are required.
2. Tick **I confirm this source and download**, then click **Download**.
3. When it finishes, tick **I confirm pending registration** and click
   **Prepare registration**.

Downloading a model does **not** make it available for chatting yet. The
home-computer owner must review and approve it first. If you do not see a
download source or do not have a fingerprint, ask your helper — do not guess.

## Privacy in plain terms

- Your messages and answers travel only between your Mac and your home
  computer, through a post-quantum encrypted connection (the strongest kind
  of encryption, designed to stay secure even against future quantum
  computers).
- The app does not save your conversations, and it does not send anything to
  the internet or to an AI company.
- Your key and identity folder are the only things that prove it is you.
  Keep them private, just like a password.

## Something went wrong

| Problem | What to try |
| --- | --- |
| "Could not establish a verified local PQC helper" | Check the identity folder path is exactly right and the folder contains its certificate files. Make sure the home computer is awake and its services are running. |
| "The client key was rejected" | Re-copy the key exactly — no spaces at the start or end. Ask your helper to confirm you have the right key. |
| "Could not connect through the PQC tunnel" | Check the Tailscale address and that the home computer is on and connected to Tailscale. |
| macOS blocks the app from opening | Right-click the app and choose **Open**, or ask a helper to run the `xattr` command above. |
| The menu-bar widget shows "N/A" | Normal for some measurements (for example, GPU or token counts) that the home computer does not report. |

If none of this helps, note exactly what the app said and ask the person who
set up the home computer — they will need the error message to help.

## Getting help

This app is a personal, local project. If something does not work, contact
the person who set it up for you. Do not post your key, identity folder, or
conversations publicly.
