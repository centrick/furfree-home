/* Furfree Home: cart + chat. Turns itself on only when the shop server answers /api/health. */
(() => {
  const CART_KEY = 'ff_cart', TOKEN_KEY = 'ff_chat_token', STARTED_KEY = 'ff_chat_started', SEEN_KEY = 'ff_chat_seen';
  const fmt = c => 'US$' + (c / 100).toFixed(2);
  const el = (tag, props = {}, ...kids) => {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === 'class') e.className = v; else if (k === 'text') e.textContent = v;
      else if (k.startsWith('on')) e.addEventListener(k.slice(2), v); else e.setAttribute(k, v);
    }
    for (const k of kids) if (k != null) e.append(k);
    return e;
  };
  const store = {
    get(k, d) { try { const v = JSON.parse(localStorage.getItem(k)); return v == null ? d : v; } catch (e) { return d; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} },
  };
  async function post(path, body) {
    const r = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || 'Something went wrong. Please try again.');
    return j;
  }

  // Affiliate links (?ref=CODE): remember the code for 30 days so it applies at checkout
  const REF_KEY = 'ff_ref';
  try {
    const r = new URLSearchParams(location.search).get('ref');
    if (r && /^[A-Za-z0-9]{3,20}$/.test(r)) store.set(REF_KEY, {code: r.toUpperCase(), t: Date.now()});
  } catch (e) {}
  const refCode = () => { const r = store.get(REF_KEY, null); return r && Date.now() - r.t < 30 * 864e5 ? r.code : ''; };

  fetch('/api/health', {cache: 'no-store'}).then(r => r.ok ? r.json() : null).then(h => {
    if (!h || !h.ok) return;
    if (h.checkout) initCart();
    initChat();
  }).catch(() => {});

  // ------------------------------------------------------------------ cart
  function initCart() {
    document.body.classList.add('has-cart');
    let cart = store.get(CART_KEY, []).filter(i => i && i.id && i.color && i.qty > 0);
    const count = el('span', {class: 'cart-count'});
    const cartBtn = el('button', {class: 'cart-btn', type: 'button', 'aria-label': 'Open cart', onclick: () => open(true)}, 'Cart ', count);
    document.querySelector('header nav').append(cartBtn);

    const list = el('div', {class: 'cart-items'});
    const total = el('strong');
    const err = el('p', {class: 'cart-err', role: 'alert'});
    const pay = el('button', {class: 'btn cart-pay', type: 'button', text: 'Checkout', onclick: checkout});
    const closeBtn = el('button', {class: 'x', type: 'button', 'aria-label': 'Close cart', text: '×', onclick: () => open(false)});
    const drawer = el('aside', {class: 'drawer', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Your cart', hidden: ''},
      el('div', {class: 'drawer-head'}, el('h2', {text: 'Your cart'}), closeBtn),
      list,
      el('div', {class: 'drawer-foot'},
        el('div', {class: 'cart-total'}, el('span', {text: 'Subtotal'}), total),
        el('p', {class: 'small', text: 'Free tracked shipping to the US and UK. You enter your address on the next page.'}),
        pay, err));
    const shade = el('div', {class: 'shade', hidden: '', onclick: () => open(false)});
    document.body.append(shade, drawer);

    function open(on) {
      drawer.hidden = shade.hidden = !on;
      document.body.classList.toggle('no-scroll', on);
      if (on) closeBtn.focus(); else cartBtn.focus();
      err.textContent = '';
    }
    document.addEventListener('keydown', e => { if (e.key === 'Escape' && !drawer.hidden) open(false); });

    function render() {
      store.set(CART_KEY, cart);
      const n = cart.reduce((s, i) => s + i.qty, 0);
      count.textContent = n ? n : '';
      cartBtn.setAttribute('aria-label', 'Open cart, ' + n + ' items');
      list.innerHTML = '';
      if (!cart.length) list.append(el('p', {class: 'cart-empty', text: 'Your cart is empty.'}));
      cart.forEach((i, idx) => {
        const set = q => { i.qty = Math.max(1, Math.min(10, q)); render(); };
        list.append(el('div', {class: 'cart-item'},
          el('img', {src: i.image, alt: ''}),
          el('div', {},
            el('div', {class: 'ci-name', text: i.name}),
            el('div', {class: 'small', text: i.color + ' · ' + fmt(i.price)}),
            el('div', {class: 'qty'},
              el('button', {type: 'button', 'aria-label': 'One less', text: '−', onclick: () => set(i.qty - 1)}),
              el('span', {text: String(i.qty)}),
              el('button', {type: 'button', 'aria-label': 'One more', text: '+', onclick: () => set(i.qty + 1)}),
              el('button', {type: 'button', class: 'rm', text: 'Remove', onclick: () => { cart.splice(idx, 1); render(); }}))),
          el('div', {class: 'ci-sum', text: fmt(i.price * i.qty)})));
      });
      total.textContent = fmt(cart.reduce((s, i) => s + i.price * i.qty, 0));
      pay.disabled = !cart.length;
    }

    document.querySelectorAll('.add').forEach(b => b.addEventListener('click', () => {
      const sec = b.closest('section');
      let color = b.dataset.color;
      if (!color) { const r = document.querySelector('input[name="' + b.dataset.group + '"]:checked'); color = r && r.value; }
      if (!color) return;
      color = color.charAt(0).toUpperCase() + color.slice(1);
      const price = Math.round(parseFloat(sec.querySelector('.price').textContent.replace(/[^0-9.]/g, '')) * 100);
      const img = sec.querySelector('.gallery img');
      const found = cart.find(i => i.id === b.dataset.product && i.color === color);
      if (found) found.qty = Math.min(10, found.qty + 1);
      else cart.push({id: b.dataset.product, color, qty: 1, price, name: sec.querySelector('h2').textContent.trim(), image: img ? img.getAttribute('src') : ''});
      render();
      b.textContent = 'Added ✓';
      setTimeout(() => { b.textContent = 'Add to cart'; }, 1400);
      open(true);
    }));

    async function checkout() {
      err.textContent = ''; pay.disabled = true; pay.textContent = 'Opening checkout…';
      try {
        const r = await post('/api/checkout', {items: cart.map(i => ({id: i.id, color: i.color, qty: i.qty})), ref: refCode()});
        location.href = r.url;
      } catch (e) {
        err.textContent = e.message; pay.disabled = false; pay.textContent = 'Checkout';
      }
    }

    render();
    if (location.hash === '#cart') open(true);
  }

  // ------------------------------------------------------------------ chat
  function initChat() {
    let token = store.get(TOKEN_KEY, '');
    let resumed = false;
    const fromLink = /^#chat=([a-f0-9]{32})$/.exec(location.hash);
    if (fromLink) { // opened from a saved chat link: continue that chat here
      token = fromLink[1]; resumed = true;
      store.set(TOKEN_KEY, token); store.set(STARTED_KEY, true); store.set(SEEN_KEY, 0);
      history.replaceState(null, '', location.pathname + location.search);
    }
    if (!/^[a-f0-9]{32}$/.test(token)) {
      const b = new Uint8Array(16); crypto.getRandomValues(b);
      token = Array.from(b, x => x.toString(16).padStart(2, '0')).join('');
      store.set(TOKEN_KEY, token);
    }
    let started = store.get(STARTED_KEY, false), lastId = 0, seen = store.get(SEEN_KEY, 0), timer = null;

    const dot = el('span', {class: 'chat-dot', hidden: ''});
    const bubble = el('button', {class: 'chat-bubble', type: 'button', 'aria-label': 'Chat with us', onclick: () => show(panel.hidden)}, 'Chat with us', dot);
    const msgs = el('div', {class: 'chat-msgs', 'aria-live': 'polite'},
      el('div', {class: 'cm shop', text: "Hi! Questions about a product, shipping or your order? Send us a message and we'll reply here."}));
    const nameIn = el('input', {placeholder: 'Your name (optional)', maxlength: '80', autocomplete: 'name'});
    const emailIn = el('input', {type: 'email', placeholder: 'Email, so we can reply if you leave', maxlength: '120', autocomplete: 'email'});
    const who = el('div', {class: 'chat-who'}, nameIn, emailIn);
    const text = el('textarea', {placeholder: 'Type your message…', maxlength: '1000', rows: '2', 'aria-label': 'Message'});
    const err = el('p', {class: 'chat-err', role: 'alert'});
    const send = el('button', {class: 'btn', type: 'submit', text: 'Send'});
    const form = el('form', {class: 'chat-form', onsubmit: e => { e.preventDefault(); submit(); }}, who, el('div', {class: 'chat-row'}, text, send), err);
    const app = (label, href) => el('a', {href, target: '_blank', rel: 'noopener', text: label});
    const apps = el('div', {class: 'chat-apps'}, el('span', {text: 'Or message us on'}),
      app('WhatsApp', 'https://wa.me/601172849329?text=' + encodeURIComponent('Hi Furfree Home, ')),
      app('Messenger', 'https://m.me/61598137013759'),
      app('Instagram', 'https://ig.me/m/furfreehome.shop'));
    const copyBtn = el('button', {type: 'button', class: 'linkish', text: 'Copy chat link', onclick: async () => {
      const link = location.origin + location.pathname + '#chat=' + token;
      try { await navigator.clipboard.writeText(link); copyBtn.textContent = 'Link copied ✓'; }
      catch (e) { window.prompt('Copy this link:', link); }
      setTimeout(() => { copyBtn.textContent = 'Copy chat link'; }, 2000);
    }});
    const save = el('p', {class: 'chat-save'}, 'Switching phone or browser? ', copyBtn,
      el('span', {text: ' and open it there. Keep it private: anyone with the link can read this chat.'}));
    form.prepend(save);
    const panel = el('div', {class: 'chat-panel', role: 'dialog', 'aria-label': 'Chat with Furfree Home', hidden: ''},
      el('div', {class: 'chat-head'},
        el('div', {}, el('strong', {text: 'Furfree Home'}), el('div', {class: 'small', text: 'We usually reply within 24 hours.'})),
        el('button', {class: 'x', type: 'button', 'aria-label': 'Close chat', text: '×', onclick: () => show(false)})),
      apps, msgs, form);
    document.body.append(panel, bubble);
    text.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submit(); } });
    who.hidden = started; save.hidden = !started;

    function show(on) {
      panel.hidden = !on;
      bubble.classList.toggle('open', on);
      if (on) { text.focus(); markSeen(); poll(); }
      schedule();
    }
    function markSeen() { seen = lastId; store.set(SEEN_KEY, seen); dot.hidden = true; }
    function schedule() {
      clearTimeout(timer);
      if (!started) return;
      timer = setTimeout(poll, panel.hidden ? 30000 : 5000);
    }
    async function poll() {
      if (!started) return;
      try {
        const r = await fetch('/api/chat/messages?token=' + token + '&after=' + lastId, {cache: 'no-store'});
        const j = await r.json();
        for (const m of j.messages || []) {
          if (m.id <= lastId) continue; // two polls can overlap
          msgs.append(el('div', {class: 'cm ' + (m.from === 'me' ? 'me' : 'shop'), text: m.text}));
          lastId = Math.max(lastId, m.id);
        }
        if ((j.messages || []).length) msgs.scrollTop = msgs.scrollHeight;
        if (panel.hidden) { if ((j.messages || []).some(m => m.from === 'shop' && m.id > seen)) dot.hidden = false; }
        else markSeen();
      } catch (e) {}
      schedule();
    }
    async function submit() {
      const t = text.value.trim();
      if (!t) return;
      err.textContent = ''; send.disabled = true;
      try {
        await post('/api/chat/send', {token, text: t, name: nameIn.value, email: emailIn.value, page: location.pathname + location.hash});
        text.value = '';
        if (!started) { started = true; store.set(STARTED_KEY, true); who.hidden = true; save.hidden = false; }
        await poll();
      } catch (e) { err.textContent = e.message; }
      send.disabled = false; text.focus();
    }
    if (resumed) show(true); else if (started) poll();
  }
})();
