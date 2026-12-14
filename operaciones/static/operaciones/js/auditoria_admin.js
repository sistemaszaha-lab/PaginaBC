document.addEventListener('DOMContentLoaded', () => {
  const results = document.querySelector('#changelist .results');
  if (!results) return;
  results.tabIndex = 0;
  results.setAttribute('role', 'region');
  results.setAttribute('aria-label', 'Credenciales e intentos de auditoría. Desplázate horizontalmente para ver todas las columnas.');
  results.setAttribute('aria-describedby', 'audit-admin-scroll-hint');
});
