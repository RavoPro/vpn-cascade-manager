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
      result.textContent = data.available
        ? 'Доступна ' + data.latest + '. Установка пока через SSH.'
        : 'Обновлений нет. Последний релиз: ' + data.latest;
    } catch (error) {
      result.textContent = error.message || 'Ошибка связи';
    } finally {
      button.disabled = false;
    }
  });
})();
