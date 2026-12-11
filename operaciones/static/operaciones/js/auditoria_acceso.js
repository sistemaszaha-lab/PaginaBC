(() => {
  const trigger = document.getElementById('auditAccessButton');
  const dialog = document.getElementById('auditAccessDialog');
  if (!trigger || !dialog) return;
  const form = document.getElementById('auditAccessForm');
  const code = document.getElementById('auditAccessCode');
  const error = document.getElementById('auditAccessError');
  const visibility = document.getElementById('auditCodeVisibility');
  const submit = form.querySelector('[type="submit"]');

  trigger.addEventListener('click', () => { error.textContent = ''; dialog.showModal(); code.focus(); });
  document.getElementById('auditAccessCancel').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    form.reset(); error.textContent = ''; code.type = 'password';
    visibility.textContent = 'Mostrar'; visibility.setAttribute('aria-label', 'Mostrar código');
    visibility.setAttribute('aria-pressed', 'false'); trigger.focus();
  });
  visibility.addEventListener('click', () => {
    const visible = code.type === 'password';
    code.type = visible ? 'text' : 'password';
    visibility.textContent = visible ? 'Ocultar' : 'Mostrar';
    visibility.setAttribute('aria-label', visible ? 'Ocultar código' : 'Mostrar código');
    visibility.setAttribute('aria-pressed', String(visible)); code.focus();
  });
  form.addEventListener('submit', async event => {
    event.preventDefault(); error.textContent = ''; submit.disabled = true;
    const payload = new FormData(form);
    code.value = '';
    try {
      const response = await fetch(form.action, {
        method: 'POST', body: payload, cache: 'no-store', credentials: 'same-origin',
        headers: {'X-CSRFToken': form.querySelector('[name="csrfmiddlewaretoken"]').value, 'Accept': 'application/json'},
      });
      const data = await response.json();
      if (!response.ok || !data.ok) { error.textContent = data.error || 'No se pudo verificar el código.'; return; }
      window.location.assign(data.url);
    } catch (_) { error.textContent = 'No se pudo verificar el código. Intenta de nuevo.'; }
    finally { submit.disabled = false; }
  });
})();
