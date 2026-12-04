(() => {
  const button = document.getElementById('vcm-update-check');
  const result = document.getElementById('vcm-update-result');
  if (!button || !result) return;
  const panel = document.createElement('div');
  panel.hidden = true;
  panel.style.cssText = 'position:fixed;inset:0;z-index:2147483647;background:rgba(10,18,32,.78);align-items:center;justify-content:center;padding:20px;box-sizing:border-box';
  panel.setAttribute('role','dialog'); panel.setAttribute('aria-modal','true'); panel.setAttribute('aria-label','Обновление VCM');
  const card = document.createElement('div');
  card.style.cssText = 'width:min(100%,460px);max-height:90vh;overflow:auto;background:#172338;color:#f1f5f9;border-radius:18px;padding:28px;box-sizing:border-box;box-shadow:0 20px 70px #0008;text-align:center';
  const spinner = document.createElement('div');
  spinner.style.cssText = 'width:48px;height:48px;border:4px solid #334155;border-top-color:#38bdf8;border-radius:50%;margin:0 auto 18px';
  const spin = spinner.animate([{transform:'rotate(0deg)'},{transform:'rotate(360deg)'}],{duration:900,iterations:Infinity});
  const heading = document.createElement('h2'); heading.textContent = 'Обновление VCM';
  const steps = document.createElement('div'); steps.style.cssText='text-align:left;line-height:2;margin-top:18px';
  const stages = [[10,'Загрузка релиза'],[20,'Проверка системы'],[40,'Резервное копирование'],[70,'Установка обновления'],[90,'Проверка панели'],[100,'Обновление завершено']];
  const close = document.createElement('button'); close.textContent='Закрыть'; close.hidden=true; close.type='button'; close.style.cssText='width:100%;margin-top:20px;padding:11px 18px;border:1px solid #475569;border-radius:9px;background:#26364d;color:#f1f5f9;font:inherit;font-weight:600;cursor:pointer'; close.addEventListener('mouseenter',()=>close.style.background='#334155'); close.addEventListener('mouseleave',()=>close.style.background='#26364d');
  const originalText = button.textContent;
  let locked = [];
  function show() {
    panel.hidden=false; panel.style.display='flex'; button.textContent='Обновление…';
    if (!locked.length) { locked=Array.from(document.body.children).filter(e=>e!==panel && !e.inert); locked.forEach(e=>e.inert=true); }
  }
  function hide() { panel.hidden=true; panel.style.display='none'; locked.forEach(e=>e.inert=false); locked=[]; button.textContent=originalText; button.disabled=false; }
  close.addEventListener('click',hide);
  function errorStyle(){spin.cancel();spinner.style.borderColor='#ef4444';spinner.textContent='×';spinner.style.display='grid';spinner.style.placeItems='center';spinner.style.color='#ef4444';spinner.style.fontSize='32px';spinner.style.lineHeight='1';heading.textContent='Ошибка обновления VCM';panel.setAttribute('aria-label',heading.textContent);label.style.color='#f87171';close.hidden=false;}
  function resetStyle(){spinner.textContent='';heading.textContent='Обновление VCM';panel.setAttribute('aria-label',heading.textContent);spinner.style.borderColor='#334155';spinner.style.borderTopColor='#38bdf8';label.style.color='';close.hidden=true;spin.play();}
  function renderSteps(percent, success=false) {
    steps.replaceChildren(...stages.map(([n,name])=>{const row=document.createElement('div');row.textContent=(success||percent>n?'✓ ':percent===n?'● ':'○ ')+name;row.style.color=success||percent>n?'#4ade80':percent===n?'#38bdf8':'#94a3b8';return row;}));
  }
  const bar = document.createElement('progress');
  bar.max = 100; bar.value = 0;
  bar.style.cssText = 'flex:1;min-width:0;height:14px;accent-color:#38bdf8';
  bar.setAttribute('aria-label', 'Прогресс обновления VCM');
  const label = document.createElement('div');
  const line=document.createElement('div');line.style.cssText='display:flex;align-items:center;gap:12px;margin-top:18px';
  const percentText=document.createElement('span');percentText.textContent='0%';line.append(bar,percentText);
  label.setAttribute('aria-live','polite');label.style.marginTop='12px';
  card.append(spinner,heading,line,label,steps,close);panel.append(card);document.body.append(panel);panel.style.display='none';renderSteps(0);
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
        show();
        resetStyle();
        bar.value = Math.max(0, Math.min(100, Number(data.percent) || 0));
        percentText.textContent = bar.value + '%'; renderSteps(bar.value, data.state === 'success'); label.textContent = phases[data.phase] || 'Обновление';
        result.textContent = '';
        if (data.state !== 'running') {
          sessionStorage.removeItem(key); since = 0;
          spin.cancel();
          if (data.state === 'success') {
            label.textContent = 'Готово. Перезагрузка панели…';
            setTimeout(() => location.reload(), 1800);
          } else { label.textContent = data.message || data.error || 'Установка не завершена. Проверьте журнал службы через SSH.'; errorStyle(); }
          return;
        }
      } else if (since) {
        if (Date.now()/1000 - since > 3000) {
          label.textContent = 'Результат не подтверждён. Проверьте службу через SSH.'; resetStyle(); spin.cancel(); heading.textContent = 'Статус обновления неизвестен'; close.hidden = false; sessionStorage.removeItem(key); since=0;
          return;
        }
        show(); resetStyle(); label.textContent = 'Ожидание запуска службы…';
      } else { setTimeout(poll, 2000); return; }
    } catch (_) {
      if (!since) { setTimeout(poll, 2000); return; }
      show(); resetStyle(); label.textContent = 'Связь потеряна. Ожидаем панель…';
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
      show(); resetStyle(); bar.value = 0; percentText.textContent='0%'; renderSteps(0); label.textContent = 'Ожидание запуска';
      try {
        await get('/api/vcm/update/start', {method:'POST', body:new URLSearchParams({csrf_token:button.dataset.csrf})});
      } catch (error) {
        label.textContent = 'Запуск не подтверждён: ' + error.message;
      }
      poll();
    } catch (error) { result.textContent = error.message || 'Ошибка связи'; }
    finally { if (!since) button.disabled = false; }
  });
  if (since) { button.disabled = true; show(); }
  poll();
})();
