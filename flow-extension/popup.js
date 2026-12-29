'use strict';

const field = id => document.getElementById(id);
const send = type => chrome.runtime.sendMessage({type});
let busy = false;
let connected = false;

async function refresh() {
  try {
    const status = await send('STATUS');
    connected = status.connected && !status.manualDisconnect;
    const ready = connected && status.flowKeyPresent;
    field('server').textContent = connected ? 'Connected' : status.manualDisconnect ? 'Disconnected' : 'Waiting';
    field('session').textContent = ready ? 'Verified' : connected ? 'Check sign-in' : 'Unchecked';
    field('headline').textContent = ready ? 'Flow connected.' : connected ? 'Check sign-in.' : 'Connect Flow Agent.';
    field('hint').textContent = ready
      ? 'Ask your agent to check your balance or create a take. Keep Chrome open while the job runs.'
      : connected
        ? 'Sign in to Google Flow in this profile, then check the session. For music, sign in to Flow Music too.'
        : 'Start the local server with the project ID from your Flow project, then connect this profile.';
    field('disconnect').hidden = status.manualDisconnect;
    field('primary').textContent = connected ? 'Check session' : 'Connect to local server';
    field('primary').disabled = busy;
  } catch {
    field('notice').textContent = 'Close and reopen this panel to reconnect to the extension.';
  }
}

async function act(type) {
  if (busy) return;
  busy = true;
  const buttons = [...document.querySelectorAll('button')];
  buttons.forEach(button => { button.disabled = true; });
  field('notice').textContent = '';
  try {
    const result = await send(type);
    if (!result?.ok) field('notice').textContent = type === 'REFRESH_TOKEN'
      ? 'Sign in to the intended account and check access to Flow.'
      : 'Check that the server is running and try connecting again.';
    else if (type === 'DISCONNECT') field('notice').textContent = 'Disconnecting does not cancel a submitted job.';
  } catch {
    field('notice').textContent = 'Could not reach the extension. Please reopen the panel.';
  } finally {
    busy = false;
    buttons.forEach(button => { button.disabled = false; });
    await refresh();
  }
}

field('open').addEventListener('click', () => act('OPEN_FLOW_TAB'));
field('disconnect').addEventListener('click', () => act('DISCONNECT'));
field('primary').addEventListener('click', () => act(connected ? 'REFRESH_TOKEN' : 'RECONNECT'));
chrome.runtime.onMessage.addListener(message => {
  if (message.type === 'STATUS_PUSH') refresh();
});
refresh();
setInterval(refresh, 5000);
