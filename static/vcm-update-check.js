(() => {
  const button = document.getElementById('vcm-update-check');
  const result = document.getElementById('vcm-update-result');
  if (!button || !result) return;
  const panel = document.createElement('div');
  panel.hidden = true;
  panel.style.cssText = 'width:100%;text-align:center;font-size:12px';
  const bar = document.createElement('progress');
  bar.max = 100; bar.value = 0;
  bar.style.cssText = 'width:100%;accent-color:#22c55e';
  bar.setAttribute('aria-label', 'Прогресс обновления VCM');
  const label = document.createElement('div');
  panel.append(bar, label);
  result.after(panel);
  const phases = {prepare:'Подготовка', download:'Загрузка релиза', preflight:'Проверка системы', backup:'Резервное копирование', install:'Установка', verify:'Проверка панели', complete:'Обновление завершено', up_to_date:'Версия актуальна', failed:'Ошибка установки'};
  const key = 'vcm-update-since';
  let since = Number(sessionStorage.getItem(key) || 0);
  let polling = false;
  async function get(path, options = {}) {
    const response = await fetch(path, {cache:'no-store', signal:AbortSignal.timeout(12000), ...options});
    const data = await response.json();
    if (!response.ok) throw new Error(data.message || 'Ошибка запроса');
    return data;
  }
  async function poll() {
    if (polling) return;
    polling = true;
    try {
      const data = await get('/api/vcm/update/status');
      const fresh = Number(data.updated_at || 0) >= since;
      if (data.state === 'running' || (since && fresh && ['success','error'].includes(data.state))) {
        if (!since) { since = Number(data.updated_at || 0); sessionStorage.setItem(key, String(since)); }
        button.disabled = true;
        panel.hidden = false;
        bar.value = Math.max(0, Math.min(100, Number(data.percent) || 0));
        label.textContent = bar.value + '% — ' + (phases[data.phase] || 'Обновление');
        result.textContent = '';
        if (data.state !== 'running') {
          sessionStorage.removeItem(key); since = 0;
          button.disabled = false;
          if (data.state === 'success') {
            result.textContent = 'Готово. Перезагрузка панели…';
            setTimeout(() => location.reload(), 1800);
          } else result.textContent = 'Установка не завершена. Проверьте журнал службы через SSH.';
          return;
        }
      } else if (since) {
        if (Date.now()/1000 - since > 3000) {
          result.textContent = 'Результат не подтверждён. Проверьте службу через SSH.';
          return;
        }
        result.textContent = 'Ожидание запуска службы…';
      } else return;
    } catch (_) {
      if (!since) return;
      result.textContent = 'Связь потеряна. Ожидаем панель…';
    } finally { polling = false; }
    setTimeout(poll, 2000);
  }
  button.addEventListener('click', async () => {
    button.disabled = true;
    result.textContent = 'Проверка обновлений…';
    try {
      const data = await get('/api/vcm/update/check');
      if (!data.available) { result.textContent = 'Обновлений нет.'; return; }
      if (!window.confirm('Установить ' + data.latest + '? Панель может временно отключиться.')) {
        result.textContent = 'Обновление отменено.'; return;
      }
      const previous = await get('/api/vcm/update/status');
      since = Math.max(Number(previous.updated_at || 0) + 0.001, 1);
      sessionStorage.setItem(key, String(since));
      panel.hidden = false; bar.value = 0; label.textContent = 'Ожидание запуска';
      try {
        await get('/api/vcm/update/start', {method:'POST', body:new URLSearchParams({csrf_token:button.dataset.csrf})});
      } catch (error) {
        result.textContent = 'Запуск не подтверждён: ' + error.message;
      }
      poll();
    } catch (error) { result.textContent = error.message || 'Ошибка связи'; }
    finally { if (!since) button.disabled = false; }
  });
  if (since) { button.disabled = true; panel.hidden = false; }
  poll();
})();
