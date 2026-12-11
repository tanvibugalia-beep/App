const express = require('express');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const { Server } = require('socket.io');

const app = express();
const server = http.createServer(app);
const io = new Server(server);
const PORT = Number(process.env.PORT || 3000);
const DATA_DIR = path.join(__dirname, 'data');
const DATA_FILE = path.join(DATA_DIR, 'daksh.json');
const COOKIE = 'daksh_session';
const sessions = new Map();
const socketUsers = new Map();
const userSockets = new Map();
fs.mkdirSync(DATA_DIR, { recursive: true });
let db = { users: [], requests: [], friends: [], messages: [] };
try { db = { ...db, ...JSON.parse(fs.readFileSync(DATA_FILE, 'utf8')) }; } catch {}
function save() { const tmp = DATA_FILE + '.tmp'; fs.writeFileSync(tmp, JSON.stringify(db)); fs.renameSync(tmp, DATA_FILE); }
function hash(password, salt = crypto.randomBytes(16).toString('hex')) { return { salt, hash: crypto.scryptSync(password, salt, 64).toString('hex') }; }
function validPassword(password, user) { const candidate = crypto.scryptSync(password, user.salt, 64); return crypto.timingSafeEqual(candidate, Buffer.from(user.passwordHash, 'hex')); }
function usernameOk(s) { return /^[a-z0-9_]{3,22}$/.test(s); }
function cookieValue(req, name) { const found = (req.headers.cookie || '').split(';').map(x => x.trim()).find(x => x.startsWith(name + '=')); return found ? decodeURIComponent(found.slice(name.length + 1)) : ''; }
function getUser(req) { const id = sessions.get(cookieValue(req, COOKIE)); return db.users.find(x => x.id === id) || null; }
function publicUser(u) { return { id: u.id, username: u.username, displayName: u.displayName, showOnline: u.showOnline !== false }; }
function pair(a, b) { return [a, b].sort().join(':'); }
function areFriends(a, b) { return db.friends.includes(pair(a, b)); }
function onlineIds() { return [...userSockets.keys()]; }
function visibleOnline(u) { return u.showOnline !== false && userSockets.has(u.id); }
function presenceFor(u) { return { ...publicUser(u), online: visibleOnline(u) }; }
function requireAuth(req, res, next) { const user = getUser(req); if (!user) return res.status(401).json({ error: 'Sign in to continue.' }); req.user = user; next(); }
app.use(express.json({ limit: '64kb' }));
app.use((req, res, next) => { res.setHeader('X-Content-Type-Options', 'nosniff'); res.setHeader('Referrer-Policy', 'same-origin'); next(); });
app.use(express.static(path.join(__dirname, 'public')));
app.get('/api/me', (req, res) => { const u = getUser(req); res.json({ user: u ? publicUser(u) : null }); });
app.post('/api/signup', (req, res) => {
  const username = String(req.body.username || '').trim().replace(/^@/, '').toLowerCase();
  const displayName = String(req.body.displayName || '').trim().slice(0, 40);
  const password = String(req.body.password || '');
  if (!usernameOk(username)) return res.status(400).json({ error: 'Username must be 3–22 characters: letters, numbers, or underscores.' });
  if (displayName.length < 2) return res.status(400).json({ error: 'Enter a display name with at least 2 characters.' });
  if (password.length < 8 || password.length > 128) return res.status(400).json({ error: 'Password must be at least 8 characters.' });
  if (db.users.some(u => u.username === username)) return res.status(409).json({ error: 'That username is already taken.' });
  const credentials = hash(password); const u = { id: crypto.randomUUID(), username, displayName, ...credentials, showOnline: true, createdAt: Date.now() };
  db.users.push(u); save(); const token = crypto.randomBytes(32).toString('hex'); sessions.set(token, u.id);
  res.cookie(COOKIE, token, { httpOnly: true, sameSite: 'strict', secure: process.env.NODE_ENV === 'production', maxAge: 30 * 864e5, path: '/' });
  res.json({ user: publicUser(u) });
});
app.post('/api/login', (req, res) => {
  const username = String(req.body.username || '').trim().replace(/^@/, '').toLowerCase(); const password = String(req.body.password || '');
  const u = db.users.find(x => x.username === username);
  if (!u || !validPassword(password, u)) return res.status(401).json({ error: 'Username or password is incorrect.' });
  const token = crypto.randomBytes(32).toString('hex'); sessions.set(token, u.id);
  res.cookie(COOKIE, token, { httpOnly: true, sameSite: 'strict', secure: process.env.NODE_ENV === 'production', maxAge: 30 * 864e5, path: '/' }); res.json({ user: publicUser(u) });
});
app.post('/api/logout', requireAuth, (req, res) => { sessions.delete(cookieValue(req, COOKIE)); res.clearCookie(COOKIE, { httpOnly: true, sameSite: 'strict', secure: process.env.NODE_ENV === 'production', path: '/' }); res.json({ ok: true }); });
app.patch('/api/settings', requireAuth, (req, res) => {
  const name = String(req.body.displayName ?? req.user.displayName).trim().slice(0, 40);
  if (name.length < 2) return res.status(400).json({ error: 'Display name must have at least 2 characters.' });
  req.user.displayName = name; req.user.showOnline = req.body.showOnline !== false; save();
  io.emit('presence', { userId: req.user.id, online: visibleOnline(req.user) });
  res.json({ user: publicUser(req.user) });
});
app.post('/api/settings/password', requireAuth, (req, res) => {
  const oldPassword = String(req.body.oldPassword || ''), newPassword = String(req.body.newPassword || '');
  if (!validPassword(oldPassword, req.user)) return res.status(400).json({ error: 'Current password is incorrect.' });
  if (newPassword.length < 8 || newPassword.length > 128) return res.status(400).json({ error: 'New password must be at least 8 characters.' });
  Object.assign(req.user, hash(newPassword)); save(); res.json({ ok: true });
});
app.get('/api/members', requireAuth, (req, res) => {
  const q = String(req.query.username || '').trim().replace(/^@/, '').toLowerCase();
  if (q.length < 2) return res.json({ members: [] });
  res.json({ members: db.users.filter(u => u.id !== req.user.id && u.username.includes(q) && !areFriends(u.id, req.user.id) && !db.requests.some(r => r.status === 'pending' && ((r.from === req.user.id && r.to === u.id) || (r.from === u.id && r.to === req.user.id)))).map(presenceFor) });
});
app.get('/api/friends', requireAuth, (req, res) => {
  const ids = db.friends.flatMap(key => { const [a, b] = key.split(':'); return a === req.user.id ? [b] : b === req.user.id ? [a] : []; });
  res.json({ friends: ids.map(id => db.users.find(u => u.id === id)).filter(Boolean).map(presenceFor) });
});
app.get('/api/requests', requireAuth, (req, res) => {
  const requests = db.requests.filter(r => r.status === 'pending' && (r.to === req.user.id || r.from === req.user.id)).map(r => ({ id: r.id, direction: r.to === req.user.id ? 'incoming' : 'outgoing', user: publicUser(db.users.find(u => u.id === (r.to === req.user.id ? r.from : r.to))) }));
  res.json({ requests });
});
app.post('/api/requests', requireAuth, (req, res) => {
  const username = String(req.body.username || '').trim().replace(/^@/, '').toLowerCase();
  const to = db.users.find(u => u.username === username);
  if (!to || to.id === req.user.id) return res.status(404).json({ error: 'No other member has that username.' });
  if (areFriends(req.user.id, to.id)) return res.status(409).json({ error: 'You are already friends.' });
  const existing = db.requests.find(r => r.status === 'pending' && ((r.from === req.user.id && r.to === to.id) || (r.to === req.user.id && r.from === to.id)));
  if (existing) return res.status(409).json({ error: existing.to === req.user.id ? 'This person already sent you a request. Accept it in Requests.' : 'Friend request already sent.' });
  db.requests.push({ id: crypto.randomUUID(), from: req.user.id, to: to.id, status: 'pending', createdAt: Date.now() }); save();
  io.to(`user:${to.id}`).emit('requests:changed'); res.json({ ok: true });
});
app.post('/api/requests/:id/accept', requireAuth, (req, res) => {
  const r = db.requests.find(x => x.id === req.params.id && x.to === req.user.id && x.status === 'pending');
  if (!r) return res.status(404).json({ error: 'That request is no longer available.' });
  r.status = 'accepted'; db.friends.push(pair(r.from, r.to)); save(); io.to(`user:${r.from}`).emit('friends:changed'); res.json({ ok: true });
});
app.delete('/api/requests/:id', requireAuth, (req, res) => { const i = db.requests.findIndex(x => x.id === req.params.id && (x.to === req.user.id || x.from === req.user.id) && x.status === 'pending'); if (i < 0) return res.status(404).json({ error: 'That request is no longer available.' }); const [r] = db.requests.splice(i, 1); save(); io.to(`user:${r.from}`).emit('requests:changed'); io.to(`user:${r.to}`).emit('requests:changed'); res.json({ ok: true }); });
app.delete('/api/friends/:id', requireAuth, (req, res) => { if (!areFriends(req.user.id, req.params.id)) return res.status(404).json({ error: 'Friend not found.' }); db.friends = db.friends.filter(k => k !== pair(req.user.id, req.params.id)); db.messages = db.messages.filter(m => pair(m.from, m.to) !== pair(req.user.id, req.params.id)); save(); io.to(`user:${req.params.id}`).emit('friends:changed'); res.json({ ok: true }); });
app.get('/api/messages/:id', requireAuth, (req, res) => { if (!areFriends(req.user.id, req.params.id)) return res.status(403).json({ error: 'You can message accepted friends only.' }); res.json({ messages: db.messages.filter(m => pair(m.from, m.to) === pair(req.user.id, req.params.id)).slice(-300) }); });
app.post('/api/messages/:id', requireAuth, (req, res) => { if (!areFriends(req.user.id, req.params.id)) return res.status(403).json({ error: 'You can message accepted friends only.' }); const text = String(req.body.text || '').trim(); if (!text || text.length > 4000) return res.status(400).json({ error: 'Message must be 1–4000 characters.' }); const message = { id: crypto.randomUUID(), from: req.user.id, to: req.params.id, text, createdAt: Date.now() }; db.messages.push(message); save(); io.to(`user:${req.params.id}`).emit('message:new', message); res.json({ message }); });

function socketUser(socket) { const raw = socket.handshake.headers.cookie || ''; const token = raw.split(';').map(x => x.trim()).find(x => x.startsWith(COOKIE + '='))?.slice(COOKIE.length + 1); const id = sessions.get(decodeURIComponent(token || '')); return db.users.find(u => u.id === id); }
io.use((socket, next) => { const u = socketUser(socket); if (!u) return next(new Error('Sign in first.')); socket.data.user = u; next(); });
io.on('connection', socket => {
  const u = socket.data.user; socketUsers.set(socket.id, u.id); socket.join(`user:${u.id}`); const count = userSockets.get(u.id) || 0; userSockets.set(u.id, count + 1);
  if (!count) io.emit('presence', { userId: u.id, online: visibleOnline(u) });
  socket.on('call:signal', ({ to, data }) => { if (typeof to !== 'string' || !areFriends(u.id, to)) return; io.to(`user:${to}`).emit('call:signal', { from: u.id, data }); });
  socket.on('disconnect', () => { socketUsers.delete(socket.id); const n = (userSockets.get(u.id) || 1) - 1; if (n <= 0) { userSockets.delete(u.id); io.emit('presence', { userId: u.id, online: false }); } else userSockets.set(u.id, n); });
});
server.listen(PORT, '0.0.0.0', () => console.log(`Daksh Connect is running at http://localhost:${PORT}`));
