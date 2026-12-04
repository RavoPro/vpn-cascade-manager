(() => {
  const button = document.getElementById('vcm-update-check');
  const result = document.getElementById('vcm-update-result');
  if (!button || !result) return;
  button.addEventListener('click', async () => {
    button.disabled = true;
    result.textContent = 'Проверка обновлений…';
    try {
      const response = await fetch('/api/vcm/update/check', {cache: 'no-store'});
      const data = await response.json();
      if (!response.ok) throw new Error(data.message || 'Ошибка проверки');
      if (!data.available) {
        result.textContent = 'Обновлений нет. Последний релиз: ' + data.latest;
        return;
      }
      if (!window.confirm('Установить ' + data.latest + '? Панель может временно отключиться.')) {
        result.textContent = 'Обновление отменено.';
        return;
      }
      const start = await fetch('/api/vcm/update/start', {
        method: 'POST', body: new URLSearchParams({csrf_token: button.dataset.csrf})
      });
      const outcome = await start.json();
      if (!start.ok) throw new Error(outcome.message || 'Ошибка запуска');
      result.textContent = outcome.message;
    } catch (error) {
      result.textContent = error.message || 'Ошибка связи';
    } finally {
      button.disabled = false;
    }
  });
})();
