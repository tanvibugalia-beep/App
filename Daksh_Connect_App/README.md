# Daksh Connect

Daksh Connect is a small username based web app with accounts, friend requests, private friend chats, online presence, voice/video calls, and profile settings.

## Run it on this computer

1. Install Node.js 20 or newer.
2. In this folder, run `npm install` once.
3. Run `npm start`.
4. Open [http://localhost:3000](http://localhost:3000).
5. Create two accounts in separate browser profiles to try sending and accepting a friend request, chatting, and calling.

Account profiles, friend links, requests, and messages are stored in `data/daksh.json`. Keep that file private and back it up if you need to preserve local accounts.

## Using it with other people

The server must be reachable by those people. Voice and video calls require HTTPS outside localhost. Before public deployment, put the app behind an HTTPS reverse proxy, use persistent private storage for `data/daksh.json`, set `NODE_ENV=production`, and configure a TURN relay for networks that block direct WebRTC connections. The current app uses a public STUN server; some network combinations will need TURN to connect reliably.

This is an early app build. It does not yet include email recovery, account verification, moderation tools, or end to end encryption. Use a unique password and do not put private information in messages.
