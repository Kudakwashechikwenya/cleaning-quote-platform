(() => {
  const chat = document.querySelector('.support-chat');
  const launcher = document.querySelector('.support-launch');
  const log = chat.querySelector('.support-messages');
  const status = chat.querySelector('[data-status]');
  const form = chat.querySelector('form');
  const handoff = chat.querySelector('[data-handoff]');
  const labels = { visitor: 'You', ai: 'Phenias', support: 'Cleaning Market support' };
  let shown = '';
  let mode = 'ai';
  let sending = false;
  let timer;

  function render(data) {
    const transcript = JSON.stringify(data.messages);
    if (transcript !== shown) {
      const greeting = { role: 'ai', text: 'Hi! How can I help?', greeting: true };
      let humanJoined = false;
      log.replaceChildren(...[greeting, ...data.messages].flatMap(message => {
        const row = document.createElement('div');
        row.className = 'support-message-row';
        if (message.role === 'visitor') row.classList.add('visitor');
        if (message.role === 'ai') {
          const avatar = document.createElement('span');
          avatar.className = 'support-avatar';
          avatar.setAttribute('aria-hidden', 'true');
          avatar.textContent = '👨🏽‍💻';
          row.append(avatar);
        }
        const bubble = document.createElement('div');
        bubble.className = 'support-bubble';
        const sender = document.createElement('strong');
        sender.className = 'support-sender';
        sender.textContent = labels[message.role];
        if (!message.greeting) bubble.append(sender);
        bubble.append(message.text);
        row.append(bubble);
        if (message.role === 'support' && !humanJoined) {
          humanJoined = true;
          const notice = document.createElement('p');
          notice.className = 'support-joined';
          notice.textContent = 'Cleaning Market support has joined the chat';
          return [notice, row];
        }
        return [row];
      }));
      log.scrollTop = log.scrollHeight;
      shown = transcript;
    }
    mode = data.mode;
    handoff.hidden = !data.handoff_enabled || mode === 'human' || !data.messages.some(message => message.role === 'visitor');
    const awaitingReply = data.messages.at(-1)?.role === 'visitor';
    status.textContent = mode === 'human' ? 'Human support will reply here.' :
      (awaitingReply && !data.handoff_enabled ? 'AI support is temporarily unavailable. Please try again shortly.' : '');
  }

  async function refresh() {
    if (!chat.open || sending) return;
    try {
      const response = await fetch(chat.dataset.endpoint);
      if (response.ok && !sending && chat.open) render(await response.json());
    } catch {
      status.textContent = 'Could not refresh chat. Trying again shortly.';
    }
  }

  async function send(data) {
    if (sending) return;
    sending = true;
    status.textContent = data.message ? (mode === 'ai' ? 'Waiting for Phenias…' : 'Sending…') : 'Requesting human support…';
    try {
      const response = await fetch(chat.dataset.endpoint, {
        method: 'POST',
        headers: { 'X-CSRFToken': chat.dataset.csrf },
        body: new URLSearchParams(data)
      });
      if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        status.textContent = error.error || 'Could not send. Please try again shortly.';
        return;
      }
      render(await response.json());
      if (data.message) form.elements.message.value = '';
    } catch {
      status.textContent = 'Could not confirm delivery. Check the conversation before retrying.';
    } finally {
      sending = false;
    }
  }

  launcher.addEventListener('click', () => {
    if (chat.open) {
      chat.close();
      return;
    }
    chat.show();
    launcher.setAttribute('aria-expanded', 'true');
    form.elements.message.focus();
    if (!shown) render({ messages: [], mode: 'ai' });
    refresh();
    timer = setInterval(refresh, 4000);
  });
  chat.querySelector('[data-close]').addEventListener('click', () => chat.close());
  chat.addEventListener('close', () => {
    clearInterval(timer);
    launcher.setAttribute('aria-expanded', 'false');
    launcher.focus();
  });
  chat.addEventListener('keydown', event => {
    if (event.key === 'Escape') chat.close();
  });
  handoff.addEventListener('click', () => send({ action: 'handoff' }));
  form.addEventListener('submit', event => {
    event.preventDefault();
    send({ message: form.elements.message.value });
  });
})();
