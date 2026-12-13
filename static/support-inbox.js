(() => {
  const log = document.querySelector('#conversation');
  const list = document.querySelector('#support-chats');
  const current = new URLSearchParams(location.search).get('chat');
  let shown = '';
  function render(messages) {
    if (!log) return;
    const transcript = JSON.stringify(messages);
    if (transcript === shown) return;
    shown = transcript;
    const labels = { visitor: 'Visitor', ai: 'Phenias (AI)', support: 'Support' };
    log.replaceChildren(...messages.map(message => {
      const line = document.createElement('p');
      line.textContent = `${labels[message.role]}: ${message.text}`;
      return line;
    }));
    log.scrollTop = log.scrollHeight;
  }
  if (log) render(JSON.parse(document.querySelector('#initial-messages').textContent));
  let refreshing = false;
  async function refresh() {
    if (refreshing || document.hidden) return;
    refreshing = true;
    try {
      const url = new URL(location.href);
      url.searchParams.set('format', 'json');
      const response = await fetch(url);
      if (!response.ok) return;
      const data = await response.json();
      render(data.messages);
      if (log) document.querySelector('#support-mode').textContent = data.mode === 'human' ? 'Human support' : 'AI answering';
      const links = data.chats.map(chat => {
        const item = document.createElement('li');
        const link = document.createElement('a');
        link.href = '?chat=' + encodeURIComponent(chat.token);
        if (chat.token === current) link.setAttribute('aria-current', 'page');
        link.textContent = `${chat.mode === 'human' ? 'Human support' : 'AI chat'} · ${chat.token.slice(0, 8)}`;
        item.append(link);
        return item;
      });
      if (links.length) list.replaceChildren(...links);
    } catch {
      // Retain the current inbox until the next refresh.
    } finally {
      refreshing = false;
    }
  }
  setInterval(refresh, 4000);
})();
