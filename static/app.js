(() => {
  'use strict';

  const token = new URLSearchParams(location.search).get('token') || '';
  const $ = (id) => document.getElementById(id);
  const state = {
    iphone: {}, telegram: {}, storage: {}, queueSummary: {}, ingest: {}, compressor: {}, transfer: {}, watcher: {}, pipeline: {},
    currentPath: '', defaultPath: '', items: [], deepItems: [], deepMode: false, viewMode: 'current',
    folderStats: new Map(), selected: new Set(), selectedFolders: new Set(), selectionMeta: new Map(), history: [], historyIndex: -1,
    index: {}, indexRoot: '', resultTotal: 0, resultHasMore: false, pageSize: 200, thumbObserver: null, searchTimer: null,
    queue: [], queueTruncated: false, queueFilter: 'active', navSeq: 0, previewItem: null, previewTimer: null,
    settingsSaving: false,
  };

  let toastTimer = null;
  let dragDepth = 0;
  let pollTimer = null;

  function esc(value) {
    return String(value ?? '').replace(/[&<>'"]/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' })[ch]);
  }

  function toast(message, error = false) {
    const el = $('toast');
    el.textContent = message;
    el.classList.toggle('error', error);
    el.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('show'), 3600);
  }

  async function api(path, options = {}) {
    const headers = new Headers(options.headers || {});
    headers.set('X-Bridge-Token', token);
    const opts = { ...options, headers, cache: 'no-store' };
    if (opts.body && !(opts.body instanceof FormData) && typeof opts.body !== 'string') {
      headers.set('Content-Type', 'application/json');
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(path, opts);
    let data = {};
    try { data = await res.json(); } catch (_) {}
    if (!res.ok || data.ok === false) throw new Error(data.error || `${res.status} ${res.statusText}`);
    return data;
  }

  function formatBytes(n) {
    n = Number(n || 0);
    if (!Number.isFinite(n) || n <= 0) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    const digits = i >= 3 ? 2 : (i >= 2 ? 1 : 0);
    return `${n.toFixed(digits)} ${units[i]}`;
  }

  function formatDuration(seconds) {
    seconds = Math.max(0, Math.round(Number(seconds || 0)));
    if (seconds < 60) return `${seconds}s`;
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes}m`;
    const hours = Math.floor(minutes / 60);
    const remainingMinutes = minutes % 60;
    if (hours < 24) return `${hours}h ${remainingMinutes}m`;
    return `${Math.floor(hours / 24)}d ${hours % 24}h`;
  }

  function formatDate(value) {
    if (!value) return '—';
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return '—';
    return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(d);
  }

  function mediaIcon(kind) {
    if (kind === 'photo') return '▧';
    if (kind === 'video') return '▶';
    if (kind === 'audio') return '♪';
    return '•';
  }

  function setTab(name) {
    document.querySelectorAll('.tab').forEach((el) => el.classList.toggle('active', el.dataset.tab === name));
    document.querySelectorAll('.view').forEach((el) => el.classList.toggle('active', el.id === `view-${name}`));
    if (name === 'queue') loadQueue().catch((e) => toast(e.message, true));
    if (name === 'settings') {
      checkTelegram(false).catch(() => {});
      loadStorage().catch(() => {});
      loadPipeline().catch(() => {});
    }
  }

  function renderPills() {
    const ip = $('iphonePill');
    if (state.iphone.connected) {
      ip.textContent = `iPhone: ${state.iphone.name || 'connected'}`;
      ip.className = 'status-pill good';
    } else {
      ip.textContent = 'iPhone: disconnected';
      ip.className = 'status-pill bad';
    }

    const disk = $('diskPill');
    if (state.storage.root) {
      disk.textContent = `${String(state.storage.root).slice(0, 2)} spool: ${formatBytes(state.storage.free)} free`;
      disk.className = Number(state.storage.free || 0) > 1024 ** 3 ? 'status-pill good' : 'status-pill bad';
    } else {
      disk.textContent = 'D: checking…';
      disk.className = 'status-pill muted';
    }

    const tg = $('telegramPill');
    if (state.telegram.target_ready || state.telegram.target) {
      tg.textContent = `Telegram: ${state.telegram.target || 'ready'}`;
      tg.className = 'status-pill good';
    } else if (state.telegram.configured) {
      tg.textContent = 'Telegram: finish setup';
      tg.className = 'status-pill muted';
    } else {
      tg.textContent = 'Telegram: setup needed';
      tg.className = 'status-pill muted';
    }
  }

  function renderUploadMode(mode) {
    mode = mode || 'media';
    document.querySelectorAll('input[name="uploadMode"]').forEach((r) => { r.checked = r.value === mode; });
    const label = mode === 'file' ? 'Original file' : (mode === 'smart' ? 'Smart' : 'Media');
    $('currentUploadMode').textContent = label;
  }

  function renderStorage(info) {
    state.storage = info || state.storage || {};
    $('spoolRoot').value = state.storage.root || '';
    $('keepSpool').checked = !!state.storage.keep_spool_after_upload;
    const total = Number(state.storage.total || 0);
    const used = Number(state.storage.used || 0);
    const pct = total ? Math.max(0, Math.min(100, used / total * 100)) : 0;
    $('storageBar').style.width = `${pct}%`;
    $('storageText').textContent = total ? `${formatBytes(state.storage.free)} free of ${formatBytes(total)}` : 'Storage unavailable';
    if ($('spoolBlackholePath')) $('spoolBlackholePath').textContent = state.storage.root || 'Spool';
    if ($('envPathLabel')) $('envPathLabel').textContent = state.storage.credentials_env_path || 'D:\TelegramMediaCloud\.env';
    if ($('envStatus')) $('envStatus').textContent = state.storage.credentials_env_ready ? '✓ API credentials loaded from .env' : '.env is ready — add API ID/hash once';
    renderPills();
  }

  function renderQueueSummary(summary) {
    state.queueSummary = summary || {};
    $('queueBadge').textContent = String(summary.total || 0);
    $('metricQueue').textContent = String(summary.total || 0);
    $('metricSafe').textContent = String(summary.safe_on_disk?.count || 0);
    $('metricSafeBytes').textContent = formatBytes(summary.safe_on_disk?.bytes || 0);
    $('metricFreed').textContent = String(summary.source_freed?.count || 0);
    $('metricFreedBytes').textContent = formatBytes(summary.source_freed?.bytes || 0);
    $('metricDone').textContent = String(summary.done?.count || 0);
    if ($('metricRetained')) $('metricRetained').textContent = String(summary.retained_verified?.count || 0);
    if ($('metricRetainedBytes')) $('metricRetainedBytes').textContent = formatBytes(summary.retained_verified?.bytes || 0);

    const need = Number(summary.needs_source?.count || 0);
    const safe = Number(summary.safe_on_disk?.count || 0);
    const banner = $('usbBanner');
    if (need > 0) {
      banner.className = 'usb-banner wait';
      $('usbBannerTitle').textContent = `Keep source connected — ${need} file${need === 1 ? '' : 's'} still need the D: copy`;
      $('usbBannerText').textContent = `${formatBytes(summary.needs_source?.bytes || 0)} still depends on the iPhone/drive. Staging happens before Telegram.`;
    } else if (safe > 0) {
      banner.className = 'usb-banner safe';
      $('usbBannerTitle').textContent = 'Pending media is safe on D: — you can unplug the iPhone/USB';
      $('usbBannerText').textContent = 'Telegram uploads now run from the local spool, not from the removable source.';
    } else {
      banner.className = 'usb-banner';
      $('usbBannerTitle').textContent = 'No source-dependent queue items';
      $('usbBannerText').textContent = 'Add media from iPhone, PC, USB, or drag-and-drop.';
    }
  }

  function renderIngest(ingest) {
    state.ingest = ingest || {};
    const pct = Number(ingest.current_pct || 0);
    $('ingestPct').textContent = `${Math.round(pct)}%`;
    $('ingestProgress').style.width = `${Math.max(0, Math.min(100, pct))}%`;
    $('ingestFile').textContent = ingest.current_name || (ingest.running ? 'Preparing…' : 'Waiting for media');
    $('ingestMessage').textContent = ingest.message || 'Queued iPhone/drive files are copied to D: immediately.';
    $('ingestBytes').textContent = `${formatBytes(ingest.current_bytes)} / ${formatBytes(ingest.current_total)}`;
    $('ingestFiles').textContent = `${ingest.files_done || 0} / ${ingest.files_total || 0} files`;
  }

  function renderWatcher(watcher) {
    state.watcher = watcher || {};
    const enabled = !!watcher?.enabled;
    const running = !!watcher?.running;
    if ($('watcherTitle')) $('watcherTitle').textContent = enabled ? (running ? `Watching every ${watcher.interval_seconds || 5}s` : 'Watcher starting…') : 'Auto-watch disabled';
    if ($('watcherMessage')) $('watcherMessage').textContent = watcher?.message || (enabled ? 'Recursively checking Spool.' : 'Use Scan + drain now for manual mode.');
    if ($('watcherScans')) $('watcherScans').textContent = `${Number(watcher?.scans || 0).toLocaleString()} scans`;
    if ($('watcherAdded')) $('watcherAdded').textContent = `${Number(watcher?.added_total || 0).toLocaleString()} discovered`;
    if ($('watcherDot')) $('watcherDot').className = `agent-dot ${enabled && running ? 'live' : ''}`;
    if ($('watcherInlineStatus')) $('watcherInlineStatus').textContent = enabled
      ? `Parser agent · every ${watcher.interval_seconds || 5}s · last +${watcher.last_added || 0}`
      : 'Parser agent · OFF (manual scan only)';
  }

  function renderCompressor(compressor) {
    state.compressor = compressor || {};
    const pct = Number(compressor?.current_pct || 0);
    if ($('compressPct')) $('compressPct').textContent = `${Math.round(pct)}%`;
    if ($('compressProgress')) $('compressProgress').style.width = `${Math.max(0, Math.min(100, pct))}%`;
    if ($('compressFile')) $('compressFile').textContent = compressor?.current_name || (compressor?.enabled ? 'Waiting for oversize video' : 'Compression disabled');
    if ($('compressMessage')) $('compressMessage').textContent = compressor?.message || 'Duration-aware bitrate targeting the Telegram file cap.';
    if ($('compressBytes')) $('compressBytes').textContent = `${formatBytes(compressor?.input_size || 0)} → ${formatBytes(compressor?.output_size || 0)}`;
    if ($('compressStatus')) $('compressStatus').textContent = compressor?.enabled ? (compressor?.running ? 'Encoding now' : 'Ready') : 'Oversize files will skip';
  }

  function renderPipelineSettings(pipeline) {
    const preserveLocalControls = state.settingsSaving;
    state.pipeline = pipeline || state.pipeline || {};
    if (!$('autoSpoolWatch')) return;
    if (!preserveLocalControls) {
      $('autoSpoolWatch').checked = !!state.pipeline.auto_spool_watch_enabled;
      $('autoWatchSeconds').value = String(state.pipeline.auto_spool_watch_seconds || 5);
      $('autoStartUpload').checked = !!state.pipeline.auto_start_upload;
      $('compressOversize').checked = !!state.pipeline.compress_oversize_videos;
      $('telegramLimit').value = String(state.pipeline.telegram_limit_mib || 2000);
      $('uploadWorkers').value = String(state.pipeline.upload_workers || 3);
      $('prioritizeLarge').checked = !!state.pipeline.prioritize_large_first;
      $('photoAlbumSize').value = String(state.pipeline.photo_album_size || 10);
      $('sweeperEnabled').checked = state.pipeline.sweeper_enabled !== false;
      if ($('humanVideoFilenames')) $('humanVideoFilenames').checked = state.pipeline.human_readable_video_filenames !== false;
      if ($('recordingCaption')) $('recordingCaption').checked = state.pipeline.include_recording_datetime_caption !== false;
    }
    $('compressOversize').disabled = state.settingsSaving;
    $('savePipelineBtn').disabled = state.settingsSaving;
    const cap = Number(state.pipeline.telegram_limit_mib || 2000) >= 4000 ? '4 GB' : '2 GB';
    $('pipelineStatusText').textContent = `Watcher ${state.pipeline.auto_spool_watch_enabled ? 'ON' : 'OFF'} · ${state.pipeline.upload_workers || 3} upload worker(s) · albums ${state.pipeline.photo_album_size || 10} · ${state.pipeline.compress_oversize_videos ? `duration-aware compress → ${cap}` : `oversize > ${cap} = skip`} · Sweeper ${state.pipeline.sweeper_enabled !== false ? 'ON' : 'OFF'}`;
  }

  async function loadPipeline() {
    const data = await api('/api/settings/pipeline');
    renderPipelineSettings(data.pipeline || {});
    renderWatcher(data.watcher || {});
    renderCompressor(data.compressor || {});
    return data;
  }

  async function savePipelineSettings(payload, successMessage = 'Pipeline agent settings saved.') {
    if (state.settingsSaving) return null;
    state.settingsSaving = true;
    $('compressOversize').disabled = true;
    $('savePipelineBtn').disabled = true;
    try {
      const saved = await api('/api/settings/pipeline', { method: 'POST', body: payload });
      const confirmed = await api('/api/settings/pipeline');
      state.settingsSaving = false;
      renderPipelineSettings(confirmed.pipeline || {});
      renderWatcher(confirmed.watcher || {});
      renderCompressor(confirmed.compressor || {});
      toast(saved.sweep?.deleted
        ? `Settings saved · Sweeper freed ${formatBytes(saved.sweep.bytes_freed)} from ${saved.sweep.deleted} verified file(s).`
        : successMessage);
      return confirmed;
    } catch (e) {
      state.settingsSaving = false;
      await loadPipeline().catch(() => {});
      toast(`Could not save pipeline settings: ${e.message}`, true);
      return null;
    } finally {
      state.settingsSaving = false;
      $('compressOversize').disabled = false;
      $('savePipelineBtn').disabled = false;
    }
  }

  function renderTransfer(transfer) {
    state.transfer = transfer || {};
    const waiting = Number(state.queueSummary?.upload_eligible?.count || 0);
    const pct = Number(transfer.overall_pct ?? transfer.current_pct ?? 0);
    $('transferPct').textContent = `${Math.round(pct)}%`;
    $('transferProgress').style.width = `${Math.max(0, Math.min(100, pct))}%`;
    $('transferFile').textContent = transfer.current_name || (transfer.running ? 'Preparing…' : (waiting ? `Ready · ${waiting.toLocaleString()} files waiting` : 'No upload running'));
    $('transferMessage').textContent = transfer.message || (waiting ? `${waiting.toLocaleString()} files are staged on D: and waiting for Telegram.` : 'Send staged media when ready.');
    $('transferBytes').textContent = transfer.current_unit === 'photos'
      ? `${Math.floor(transfer.current_bytes || 0)} / ${transfer.current_total || 0} photos`
      : `${formatBytes(transfer.current_bytes)} / ${formatBytes(transfer.current_total)}`;
    const rate = Number(transfer.bytes_per_second || 0);
    const eta = transfer.eta_seconds;
    $('transferEta').textContent = transfer.running
      ? (rate > 0 && eta != null ? `ETA ${formatDuration(eta)} · ${formatBytes(rate)}/s` : 'ETA calculating…')
      : 'ETA starts with upload';
    $('transferFiles').textContent = `${Number(transfer.files_done || 0).toLocaleString()} completed this run · ${waiting.toLocaleString()} waiting`;
    if ($('uploadWorkerState')) $('uploadWorkerState').textContent = `Uploaders ${transfer.active_workers || 0}/${transfer.worker_limit || 3}`;
    if ($('verifierState')) $('verifierState').textContent = `Verifier ${transfer.verifying || 0}`;
    if ($('sweeperState')) $('sweeperState').textContent = `Sweeper ${transfer.cleaning || 0}`;
    $('startUploadBtn').disabled = !!transfer.running;
    $('startUploadBtn').classList.toggle('hidden', !!transfer.running);
    $('stopTransferBtn').classList.toggle('hidden', !transfer.running);
  }

  async function bootstrap() {
    if (!token) {
      toast('Open this app from the BAT launcher so the local authorization token is included.', true);
      return;
    }
    const data = await api('/api/bootstrap');
    state.telegram = data.telegram || {};
    renderStorage(data.storage || {});
    renderQueueSummary(data.queue || {});
    renderIngest(data.ingest || {});
    renderCompressor(data.compressor || {});
    renderTransfer(data.transfer || {});
    renderWatcher(data.watcher || {});
    renderPipelineSettings(data.pipeline || {});
    renderUploadMode(data.telegram?.upload_mode || 'media');
    renderPills();
    await Promise.allSettled([refreshIphone(true), loadQueue()]);
    schedulePoll(900);
  }

  async function loadStorage() {
    const data = await api('/api/storage/status');
    renderStorage(data);
  }

  async function refreshIphone(initial = false) {
    try {
      const data = await api('/api/iphone/status');
      state.iphone = data;
      $('iphoneHelp').classList.toggle('hidden', !!data.connected);
      renderPills();
      if (data.connected) {
        state.defaultPath = data.default_path || '';
        state.indexRoot = state.defaultPath;
        await loadIndexStatus(false).catch(() => {});
        if (initial || !state.currentPath) await navigateTo(state.defaultPath, initial ? 'replace' : 'push');
        else await loadBrowse(state.currentPath);
      } else {
        state.items = [];
        state.deepItems = [];
        state.currentPath = '';
        state.index = {};
        renderIndexStatus({});
        renderBreadcrumbs();
        renderFiles();
      }
    } catch (e) {
      state.iphone = { connected: false };
      $('iphoneHelp').classList.remove('hidden');
      renderPills();
      $('fileList').innerHTML = `<div class="empty-state">${esc(e.message)}</div>`;
    }
  }

  function hasFullIndex() {
    const c = state.index?.cache || {};
    return !!c.finished_utc;
  }

  function renderIndexStatus(index) {
    state.index = index || {};
    const cache = state.index.cache || {};
    const running = !!state.index.running;
    const cached = !!cache.finished_utc;
    const badge = $('cacheBadge');
    const scanBtns = [$('scanAllBtn'), $('scanAllInlineBtn')].filter(Boolean);
    $('stopScanBtn').classList.toggle('hidden', !running);
    $('indexProgress').classList.toggle('hidden', !running);

    if (running) {
      badge.textContent = 'Scanning + caching';
      badge.className = 'cache-badge busy';
      $('indexSummary').textContent = `${Number(state.index.count || 0).toLocaleString()} media found · ${formatBytes(state.index.bytes || 0)} indexed this pass. Old cached results stay usable while the refresh runs.`;
      $('indexCurrent').textContent = state.index.current_path ? `Reading: ${state.index.current_path}` : 'Finalizing folder sizes…';
      scanBtns.forEach((b) => { b.disabled = true; b.textContent = 'Scanning iPhone…'; });
    } else if (cached) {
      badge.textContent = `${Number(cache.media_count || 0).toLocaleString()} cached`;
      badge.className = 'cache-badge ready';
      const when = cache.finished_utc ? formatDate(cache.finished_utc) : 'earlier';
      $('indexSummary').textContent = `${formatBytes(cache.media_bytes || 0)} of media metadata cached on D:. Navigation, global search, big-file sorting and folder sizes use this cache.`;
      $('indexCurrent').textContent = `Last full scan: ${when}${state.index.last_error ? ` · last refresh issue: ${state.index.last_error}` : ''}`;
      scanBtns.forEach((b) => { b.disabled = false; b.textContent = '↻ Refresh full index'; });
    } else {
      badge.textContent = 'No full cache yet';
      badge.className = 'cache-badge';
      $('indexSummary').textContent = 'Scan once, then big-file search, folder sizes, navigation and sorting run from D: cache instead of repeatedly fighting the iPhone.';
      $('indexCurrent').textContent = state.index.last_error || '';
      scanBtns.forEach((b) => { b.disabled = !state.iphone.connected; b.textContent = '⚡ Scan whole iPhone'; });
    }
  }

  async function loadIndexStatus(refreshViewOnFinish = false) {
    if (!state.iphone.connected) return null;
    const wasRunning = !!state.index?.running;
    const root = state.defaultPath || state.indexRoot || '';
    const data = await api(`/api/iphone/index/status?root=${encodeURIComponent(root)}`);
    renderIndexStatus(data.index || {});
    if (refreshViewOnFinish && wasRunning && !state.index.running && state.index.status === 'ready') {
      if (state.viewMode === 'bigfiles' || state.viewMode === 'bigfolders' || state.viewMode === 'deep') await loadIndexView(state.viewMode, true);
      else await loadBrowse(state.currentPath);
      toast('iPhone index refreshed. Big files and folder sizes are now cache-fast.');
    }
    return data.index || {};
  }

  async function startIndexScan() {
    if (!state.iphone.connected) return toast('Connect and unlock the iPhone first.', true);
    try {
      const data = await api('/api/iphone/index/start', { method: 'POST', body: { root: state.defaultPath } });
      renderIndexStatus(data.index || {});
      toast('Full iPhone media scan started. You can keep browsing cached results while it runs.');
    } catch (e) { toast(e.message, true); }
  }

  async function stopIndexScan() {
    try {
      const data = await api('/api/iphone/index/stop', { method: 'POST', body: {} });
      renderIndexStatus(data.index || {});
      toast('Stopping the index scan safely… existing cache is kept.');
    } catch (e) { toast(e.message, true); }
  }

  async function clearIndexCache() {
    if (!confirm('Clear the persistent iPhone metadata index? This does NOT delete any photos/videos. Thumbnails already cached on D: are kept.')) return;
    try {
      const data = await api('/api/iphone/index/clear', { method: 'POST', body: { root: state.defaultPath, thumbnails: false } });
      renderIndexStatus(data.index || {});
      toast('iPhone metadata index cleared. Folder browsing cache may still be rebuilt as you browse.');
      await loadBrowse(state.currentPath || state.defaultPath, { refreshLive: true });
    } catch (e) { toast(e.message, true); }
  }

  async function navigateTo(path, historyMode = 'push') {
    path = String(path || '').replace(/^\\+|\\+$/g, '');
    if (historyMode === 'push') {
      state.history = state.history.slice(0, state.historyIndex + 1);
      if (state.history[state.history.length - 1] !== path) state.history.push(path);
      state.historyIndex = state.history.length - 1;
    } else if (historyMode === 'replace') {
      if (state.historyIndex < 0) { state.history = [path]; state.historyIndex = 0; }
      else state.history[state.historyIndex] = path;
    }
    await loadBrowse(path);
    updateNavButtons();
  }

  function updateNavButtons() {
    const indexView = ['bigfiles', 'bigfolders'].includes(state.viewMode);
    $('backBtn').disabled = indexView || state.historyIndex <= 0;
    $('forwardBtn').disabled = indexView || state.historyIndex < 0 || state.historyIndex >= state.history.length - 1;
    $('upBtn').disabled = indexView || !state.currentPath;
  }

  function setViewButtons() {
    $('currentFolderViewBtn').classList.toggle('active', state.viewMode === 'current' || state.viewMode === 'deep');
    $('bigFilesViewBtn').classList.toggle('active', state.viewMode === 'bigfiles');
    $('bigFoldersViewBtn').classList.toggle('active', state.viewMode === 'bigfolders');
    $('deepSearchBtn').setAttribute('aria-pressed', state.viewMode === 'deep' ? 'true' : 'false');
    $('typeFilter').disabled = state.viewMode === 'bigfolders';
    $('fileSearch').placeholder = state.viewMode === 'bigfolders' ? 'Search cached folders' : (state.viewMode === 'bigfiles' ? 'Search every cached media file' : (state.viewMode === 'deep' ? 'Search all files below this folder' : 'Search this folder'));
    $('deepSearchLabel').textContent = state.viewMode === 'bigfolders' ? 'Cached folder totals' : (state.viewMode === 'bigfiles' ? 'Whole iPhone index' : (state.viewMode === 'deep' ? 'All files below' : 'Current folder'));
    $('folderMediaUnit').textContent = state.viewMode === 'bigfolders' ? 'folders' : 'media';
    updateNavButtons();
  }

  async function loadBrowse(path, { refreshLive = false } = {}) {
    if (!state.iphone.connected) return;
    const seq = ++state.navSeq;
    state.viewMode = 'current';
    state.deepMode = false;
    setViewButtons();
    $('fileList').innerHTML = '<div class="loading-row">Opening folder…</div>';
    $('loadMoreBtn').classList.add('hidden');
    $('resultCount').textContent = '';
    $('folderScanStatus').textContent = refreshLive ? 'Reading iPhone now…' : 'Opening cached listing…';
    const data = await api(`/api/iphone/browse?path=${encodeURIComponent(path || '')}&refresh=${refreshLive ? '1' : '0'}`);
    if (seq !== state.navSeq) return;
    state.currentPath = data.path || '';
    state.items = Array.isArray(data.items) ? data.items : [];
    state.deepItems = [];
    state.folderStats = new Map();
    state.resultTotal = state.items.length;
    state.resultHasMore = false;
    renderBreadcrumbs();
    renderFiles();
    updateSelectionBar();
    $('folderScanStatus').textContent = data.cache_source === 'full-index'
      ? '⚡ Full-index cache'
      : (data.cached ? '⚡ Folder cache' : 'iPhone read cached');
    if (data.warning) toast(`Using cached folder: ${data.warning}`, true);

    if (hasFullIndex()) {
      scanFolderSizes(seq).catch((e) => { if (seq === state.navSeq) $('folderScanStatus').textContent = `Cache stats: ${e.message}`; });
    } else {
      $('folderMediaCount').textContent = String(state.items.filter((x) => !x.is_folder && x.is_media).length || '—');
      $('folderMediaSize').textContent = 'scan for total';
    }
  }

  async function scanFolderSizes(seq = state.navSeq) {
    if (!hasFullIndex()) return;
    const data = await api(`/api/iphone/analyze?path=${encodeURIComponent(state.currentPath)}&include_items=0`);
    if (seq !== state.navSeq) return;
    state.folderStats = new Map((data.folders || []).map((x) => [String(x.relative_path || '').toLowerCase(), x]));
    $('folderMediaCount').textContent = String(data.total_media_count ?? '—');
    $('folderMediaSize').textContent = formatBytes(data.total_media_bytes || 0);
    $('folderScanStatus').textContent = `⚡ Cached · ${Number(data.total_media_count || 0).toLocaleString()} media`;
    renderFiles();
  }

  async function enableDeepSearch(enable = true) {
    if (!enable) return loadBrowse(state.currentPath);
    if (!hasFullIndex()) {
      toast('All-subfolder search uses the persistent index so we do not hammer the iPhone. Starting a full scan first.');
      await startIndexScan();
      return;
    }
    state.viewMode = 'deep';
    state.deepMode = true;
    $('sortBy').value = $('sortBy').value || 'size-desc';
    setViewButtons();
    await loadIndexView('deep', true);
  }

  async function loadIndexView(mode, reset = true) {
    if (!hasFullIndex()) {
      toast('Scan the iPhone once first. After that this view is instant from D: cache.', true);
      return;
    }
    state.viewMode = mode;
    state.deepMode = mode === 'deep';
    if (mode === 'bigfiles' || mode === 'bigfolders') $('sortBy').value = 'size-desc';
    setViewButtons();
    const path = (mode === 'deep') ? state.currentPath : state.defaultPath;
    const view = mode === 'bigfolders' ? 'folders' : 'media';
    const offset = reset ? 0 : state.items.length;
    if (reset) {
      state.items = [];
      $('fileList').innerHTML = '<div class="loading-row">Reading persistent iPhone index…</div>';
    }
    const qs = new URLSearchParams({
      path: path || '', view, q: $('fileSearch').value.trim(), kind: $('typeFilter').value,
      sort: $('sortBy').value, offset: String(offset), limit: String(state.pageSize),
    });
    const data = await api(`/api/iphone/index/query?${qs.toString()}`);
    state.items = reset ? (data.items || []) : state.items.concat(data.items || []);
    state.resultTotal = Number(data.total || 0);
    state.resultHasMore = !!data.has_more;
    $('folderMediaCount').textContent = Number(data.total || 0).toLocaleString();
    $('folderMediaSize').textContent = mode === 'bigfolders' ? 'folder totals' : formatBytes(data.total_bytes || 0);
    $('folderScanStatus').textContent = `⚡ D: cache · ${Number(data.total || 0).toLocaleString()} result${Number(data.total || 0) === 1 ? '' : 's'}`;
    renderBreadcrumbs();
    renderFiles();
    updateSelectionBar();
  }

  function renderBreadcrumbs() {
    if (state.viewMode === 'bigfiles' || state.viewMode === 'bigfolders') {
      const label = state.viewMode === 'bigfolders' ? 'Big folders' : 'Big files';
      $('breadcrumbs').innerHTML = `<button class="crumb" type="button" data-root="1">Apple iPhone</button><span class="crumb-sep">›</span><span class="crumb result-mode-note">Media index</span><span class="crumb-sep">›</span><span class="crumb result-mode-note">${label}</span>`;
      $('breadcrumbs').querySelector('[data-root]')?.addEventListener('click', () => loadBrowse(state.currentPath || state.defaultPath).catch((e) => toast(e.message, true)));
      updateNavButtons();
      return;
    }
    const parts = state.currentPath ? state.currentPath.split('\\').filter(Boolean) : [];
    let html = `<button class="crumb" type="button" data-crumb="">Apple iPhone</button>`;
    let accum = '';
    for (const part of parts) {
      accum = accum ? `${accum}\\${part}` : part;
      html += `<span class="crumb-sep">›</span><button class="crumb" type="button" data-crumb="${encodeURIComponent(accum)}">${esc(part)}</button>`;
    }
    if (state.viewMode === 'deep') html += '<span class="crumb-sep">›</span><span class="crumb result-mode-note">All below</span>';
    $('breadcrumbs').innerHTML = html;
    $('breadcrumbs').querySelectorAll('.crumb[data-crumb]').forEach((btn) => {
      btn.addEventListener('click', () => navigateTo(decodeURIComponent(btn.dataset.crumb || ''), 'push').catch((e) => toast(e.message, true)));
    });
    updateNavButtons();
  }

  function itemFolderStat(it) {
    if (it.is_folder && (Number(it.size || 0) || Number(it.count || 0))) return { size: Number(it.size || 0), count: Number(it.count || 0), latest: it.modified };
    return state.folderStats.get(String(it.relative_path || '').toLowerCase()) || null;
  }

  function filteredItems() {
    if (state.viewMode !== 'current') return state.items;
    const q = $('fileSearch').value.trim().toLowerCase();
    const filter = $('typeFilter').value;
    const sort = $('sortBy').value;
    let items = state.items.filter((it) => {
      const searchHay = `${it.name || ''} ${it.relative_path || ''}`.toLowerCase();
      if (q && !searchHay.includes(q)) return false;
      if (it.is_folder) return true;
      if (!it.is_media) return false;
      return filter === 'media' || it.kind === filter;
    });
    const cmpName = (a, b) => String(a.name || '').localeCompare(String(b.name || ''), undefined, { numeric: true, sensitivity: 'base' });
    const itemSize = (it) => it.is_folder ? Number(itemFolderStat(it)?.size || 0) : Number(it.size || 0);
    items.sort((a, b) => {
      if (!!a.is_folder !== !!b.is_folder && sort !== 'size-desc') return a.is_folder ? -1 : 1;
      if (sort === 'size-desc') return itemSize(b) - itemSize(a) || cmpName(a, b);
      if (sort === 'name-asc') return cmpName(a, b);
      const ad = a.modified ? new Date(a.modified).getTime() : 0;
      const bd = b.modified ? new Date(b.modified).getTime() : 0;
      if (sort === 'date-asc') return ad - bd || cmpName(a, b);
      return bd - ad || cmpName(a, b);
    });
    return items;
  }

  function thumbUrlForIphone(it) {
    return `/api/thumb/iphone?token=${encodeURIComponent(token)}&path=${encodeURIComponent(it.relative_path || '')}&name=${encodeURIComponent(it.name || '')}`;
  }

  function armLazyThumbs() {
    const imgs = Array.from($('fileList').querySelectorAll('img[data-src]'));
    if (!imgs.length) return;
    if (!('IntersectionObserver' in window)) {
      imgs.forEach((img) => { img.src = img.dataset.src; img.removeAttribute('data-src'); });
      return;
    }
    if (state.thumbObserver) state.thumbObserver.disconnect();
    state.thumbObserver = new IntersectionObserver((entries, obs) => {
      entries.forEach((entry) => {
        if (!entry.isIntersecting) return;
        const img = entry.target;
        img.src = img.dataset.src;
        img.removeAttribute('data-src');
        img.classList.remove('thumb-pending');
        obs.unobserve(img);
      });
    }, { rootMargin: '500px 0px' });
    imgs.forEach((img) => state.thumbObserver.observe(img));
  }

  function setSelectedItem(it, checked) {
    const path = String(it.relative_path || '');
    if (!path) return;
    if (it.is_folder) {
      if (checked) state.selectedFolders.add(path); else state.selectedFolders.delete(path);
    } else {
      if (checked) state.selected.add(path); else state.selected.delete(path);
    }
    if (checked) state.selectionMeta.set(path, it); else state.selectionMeta.delete(path);
  }

  function renderFiles() {
    if (!state.iphone.connected) {
      $('fileList').innerHTML = '<div class="empty-state">Connect and unlock your iPhone to browse its media. You can still drag/drop or Add files from the PC.</div>';
      return;
    }
    const items = filteredItems();
    if (!items.length) {
      $('fileList').innerHTML = `<div class="empty-state">${state.viewMode === 'current' ? 'No matching media here.' : 'No cached results match this view.'}</div>`;
      $('loadMoreBtn').classList.add('hidden');
      $('resultCount').textContent = state.viewMode === 'current' ? '' : `0 of ${state.resultTotal || 0}`;
      return;
    }
    $('fileList').innerHTML = items.map((it) => {
      const key = encodeURIComponent(it.relative_path || '');
      if (it.is_folder) {
        const stat = itemFolderStat(it);
        const checked = state.selectedFolders.has(it.relative_path) ? 'checked' : '';
        const selectedClass = checked ? ' selected' : '';
        const pathLine = state.viewMode === 'bigfolders' ? it.relative_path : (stat ? `${Number(stat.count || 0).toLocaleString()} media inside` : 'Folder · scan index for total size');
        return `<div class="file-row folder bulk-view${selectedClass}" data-folder="${key}">
          <label class="check-wrap"><input class="folder-check" type="checkbox" data-path="${key}" ${checked}><span></span></label><div class="folder-icon">📁</div>
          <div class="file-name"><div class="file-title">${esc(it.name)}</div><div class="file-path">${esc(pathLine)}</div></div>
          <span class="type-tag">Folder</span><span class="folder-size">${stat ? formatBytes(stat.size) : '…'}</span><span>${esc(formatDate(stat?.latest || it.modified))}</span>
        </div>`;
      }
      const checked = state.selected.has(it.relative_path) ? 'checked' : '';
      const selectedClass = checked ? ' selected' : '';
      const play = it.kind === 'video' ? '<span class="play-dot">▶</span>' : '';
      const pathLabel = state.viewMode === 'current' ? (it.kind === 'video' ? 'Video' : it.kind === 'photo' ? 'Photo' : 'Audio') : it.relative_path;
      const thumb = it.kind === 'audio'
        ? `<button class="file-thumb preview-btn" type="button" data-preview="${key}"><span class="fallback-icon">♪</span></button>`
        : `<button class="file-thumb preview-btn" type="button" data-preview="${key}"><span class="fallback-icon">${mediaIcon(it.kind)}</span><img class="thumb-pending" data-src="${thumbUrlForIphone(it)}" alt="" loading="lazy">${play}</button>`;
      return `<div class="file-row${selectedClass}">
        <label class="check-wrap"><input class="file-check" type="checkbox" data-path="${key}" ${checked}><span></span></label>
        ${thumb}
        <div class="file-name"><div class="file-title">${esc(it.name)}</div><div class="file-path">${esc(pathLabel)}</div></div>
        <span class="type-tag">${esc(it.kind || 'media')}</span><span>${formatBytes(it.size)}</span><span>${esc(formatDate(it.modified))}</span>
      </div>`;
    }).join('');

    $('fileList').querySelectorAll('.file-thumb img').forEach((img) => img.addEventListener('error', () => { img.style.display = 'none'; }));
    armLazyThumbs();
    $('fileList').querySelectorAll('[data-folder]').forEach((row) => {
      row.addEventListener('dblclick', (ev) => {
        if (ev.target.closest('input,label')) return;
        navigateTo(decodeURIComponent(row.dataset.folder || ''), 'push').catch((e) => toast(e.message, true));
      });
      row.addEventListener('click', (ev) => {
        if (ev.target.closest('button,input,label')) return;
        navigateTo(decodeURIComponent(row.dataset.folder || ''), 'push').catch((e) => toast(e.message, true));
      });
    });
    $('fileList').querySelectorAll('.file-check, .folder-check').forEach((box) => box.addEventListener('change', () => {
      const path = decodeURIComponent(box.dataset.path || '');
      const it = items.find((x) => x.relative_path === path);
      if (it) setSelectedItem(it, box.checked);
      updateSelectionBar();
      box.closest('.file-row')?.classList.toggle('selected', box.checked);
    }));
    $('fileList').querySelectorAll('.preview-btn').forEach((btn) => btn.addEventListener('click', () => {
      const path = decodeURIComponent(btn.dataset.preview || '');
      const it = items.find((x) => x.relative_path === path) || state.selectionMeta.get(path);
      if (it) openIphonePreview(it).catch((e) => toast(e.message, true));
    }));

    $('loadMoreBtn').classList.toggle('hidden', !state.resultHasMore || state.viewMode === 'current');
    $('resultCount').textContent = state.viewMode === 'current'
      ? `${items.length.toLocaleString()} item${items.length === 1 ? '' : 's'} shown`
      : `Showing ${state.items.length.toLocaleString()} of ${state.resultTotal.toLocaleString()}`;
    updateSelectionBar();
  }

  function updateSelectionBar() {
    const meta = Array.from(state.selectionMeta.values());
    const fileCount = meta.filter((x) => !x.is_folder).length;
    const folderCount = meta.filter((x) => x.is_folder).length;
    const bytes = meta.reduce((sum, x) => sum + Number(x.size || itemFolderStat(x)?.size || 0), 0);
    const pieces = [];
    if (fileCount) pieces.push(`${fileCount} file${fileCount === 1 ? '' : 's'}`);
    if (folderCount) pieces.push(`${folderCount} folder${folderCount === 1 ? '' : 's'}`);
    $('selectionCount').textContent = pieces.length ? `${pieces.join(' + ')} selected` : '0 selected';
    $('selectionSize').textContent = bytes ? `${formatBytes(bytes)}${folderCount && fileCount ? ' approx.' : ''}` : '0 B';
    $('keepSelectedBtn').disabled = !meta.length;
    $('moveSelectedBtn').disabled = !meta.length;
    const visible = filteredItems();
    $('selectAllVisible').checked = !!visible.length && visible.every((it) => it.is_folder ? state.selectedFolders.has(it.relative_path) : state.selected.has(it.relative_path));
  }

  function clearSelection() {
    state.selected.clear();
    state.selectedFolders.clear();
    state.selectionMeta.clear();
    renderFiles();
    updateSelectionBar();
  }

  async function queueIphoneSelection(deleteSource = true, extraFolders = []) {
    const direct = Array.from(state.selectionMeta.values()).filter((x) => !x.is_folder);
    const folders = Array.from(new Set([...state.selectedFolders, ...extraFolders].filter(Boolean)));
    if (!direct.length && !folders.length) return toast('Select media files or folders first.');
    const data = await api('/api/queue/add-iphone-selection', { method: 'POST', body: { items: direct, folders, delete_source: deleteSource } });
    clearSelection();
    renderQueueSummary(data.summary || {});
    const via = data.cache_used ? 'from the persistent index' : 'after reading the selected folder';
    toast(deleteSource
      ? `Queued ${data.added} of ${data.found} media ${via}. D: staging begins now; each source is deleted only after its D: copy verifies.`
      : `Queued ${data.added} of ${data.found} media ${via}. Originals will be kept.`);
    await loadQueue();
  }

  async function queueIphoneItems(items, deleteSource = true) {
    if (!items.length) return toast('Select some media first.');
    const data = await api('/api/queue/add-iphone', { method: 'POST', body: { items, delete_source: deleteSource } });
    renderQueueSummary(data.summary || {});
    toast(deleteSource
      ? `Queued ${data.added}. D: staging starts now; the iPhone source is removed only after verification.`
      : `Queued ${data.added}. Copying to D: while keeping the iPhone source.`);
    await loadQueue();
  }

  async function nativePick({ deleteSource = false, mode = 'files' } = {}) {
    const label = deleteSource ? 'Choose media to MOVE into D:' : 'Choose media to add';
    toast(`${label} — the Windows picker may open behind the browser.`);
    const data = await api('/api/local/pick', { method: 'POST', body: { delete_source: deleteSource, mode } });
    if (!data.picked) return toast('Nothing selected.');
    toast(deleteSource
      ? `Queued ${data.added} file(s). Each source is deleted only after its verified D: copy exists.`
      : `Queued ${data.added} file(s). Originals are kept.`);
    await loadQueue();
    setTab('queue');
  }

  async function loadQueue() {
    const data = await api('/api/queue');
    state.queue = data.items || [];
    state.queueTruncated = !!data.truncated;
    renderQueueSummary(data.summary || {});
    renderIngest(data.ingest || {});
    renderCompressor(data.compressor || {});
    renderTransfer(data.transfer || {});
    renderWatcher(data.watcher || {});
    renderPipelineSettings(data.pipeline || state.pipeline || {});
    renderQueue();
    return data;
  }

  function queueStatus(item) {
    if (item.status === 'done') return { cls: 'done', text: item.stage_path ? 'Cloud verified · kept local' : 'Cloud verified · swept' };
    if (item.status === 'uploading') return { cls: 'wait', text: 'Uploading' };
    if (item.status === 'uploaded_pending_verify') return { cls: 'wait', text: 'Uploaded · verifying' };
    if (item.status === 'verified_pending_cleanup') return { cls: 'safe', text: 'Verified · sweeping' };
    if (item.status === 'compressing') return { cls: 'wait', text: 'Compressing' };
    if (item.status === 'compression_error') return { cls: 'error', text: 'Compression error' };
    if (item.status === 'skipped_oversize') return { cls: 'error', text: 'Oversize · skipped' };
    if (item.status === 'verify_error') return { cls: 'error', text: 'Verify error' };
    if (item.status === 'cleanup_error') return { cls: 'error', text: 'Sweeper error' };
    if (item.status === 'staging') return { cls: 'wait', text: 'Copying to D:' };
    if (item.status === 'queued') return { cls: 'wait', text: 'Waiting for D:' };
    if (item.status === 'ingest_error') return { cls: 'error', text: 'Ingest error' };
    if (item.status === 'upload_error') return { cls: 'error', text: 'Upload error' };
    if (item.stage_path) return { cls: 'safe', text: item.compression_status === 'ready' ? 'Compressed · ready' : (item.source_deleted ? 'Safe on D: · source freed' : 'Safe on D:') };
    return { cls: 'wait', text: item.status || 'Waiting' };
  }

  function filteredQueue() {
    return state.queue.filter((it) => {
      if (state.queueFilter === 'all') return true;
      if (state.queueFilter === 'done') return it.status === 'done';
      if (state.queueFilter === 'safe') return !!it.stage_path && it.status !== 'done';
      if (state.queueFilter === 'errors') return ['ingest_error','upload_error','compression_error','verify_error','cleanup_error','skipped_oversize'].includes(it.status) || !!it.source_delete_error;
      return ['queued','staging','compressing','uploading','uploaded_pending_verify','verified_pending_cleanup'].includes(it.status);
    });
  }

  function queueSourceLabel(it) {
    if (it.source_type === 'iphone') return it.source_deleted ? 'iPhone source removed' : 'iPhone';
    if (it.source_type === 'drop') return 'Drag/drop · original kept';
    if (it.source_type === 'spool') return 'Spool blackhole · direct cloud drain';
    if (it.source_type === 'local') return it.source_deleted ? 'Drive source removed' : 'PC / drive source kept';
    return it.source_type || 'Media';
  }

  function renderQueue() {
    const items = filteredQueue();
    if (!items.length) {
      $('queueList').innerHTML = '<div class="empty-state">No items in this view.</div>';
      return;
    }
    let html = items.map((it) => {
      const stat = queueStatus(it);
      const thumb = (it.stage_path && ['photo', 'video'].includes(it.kind))
        ? `<img src="/api/thumb/queue/${encodeURIComponent(it.id)}?token=${encodeURIComponent(token)}" alt="" loading="lazy">`
        : `<span>${mediaIcon(it.kind)}</span>`;
      const err = it.source_delete_error || it.last_error;
      const recorded = (it.kind === 'video' && it.recorded_at)
        ? `<small>Recorded ${esc(formatDate(it.recorded_at))}${it.recorded_at_is_fallback ? ' · filesystem date' : ''}</small>`
        : '';
      return `<div class="queue-item" data-qid="${esc(it.id)}">
        <button class="queue-thumb" type="button" data-action="preview" title="Preview">${thumb}</button>
        <div class="queue-name"><strong>${esc(it.name)}</strong><small>${esc(queueSourceLabel(it))} · ${esc(it.relative_path || '')}</small>${recorded}${it.duration_seconds ? `<small>Duration ${Math.floor(Number(it.duration_seconds)/60)}:${String(Math.round(Number(it.duration_seconds)%60)).padStart(2,'0')}${it.compressed_size ? ` · compressed ${formatBytes(it.compressed_size)}` : ''}</small>` : (it.compressed_size ? `<small>Compressed ${formatBytes(it.compressed_size)}</small>` : '')}${err ? `<small title="${esc(err)}">⚠ ${esc(err)}</small>` : ''}</div>
        <div class="queue-status"><span class="status-badge ${stat.cls}">${esc(stat.text)}</span>${it.stage_path ? `<div class="file-path">D: ${formatBytes(it.stage_size || it.size)}</div>` : ''}</div>
        <span>${formatBytes(it.size)}</span>
        <div class="queue-actions">
          ${it.source_delete_error ? '<button class="text-btn" type="button" data-action="retry-delete">Free source</button>' : ''}
          ${['ingest_error','upload_error','compression_error','verify_error','cleanup_error','skipped_oversize'].includes(it.status) ? '<button class="text-btn" type="button" data-action="retry">Retry</button>' : ''}
          <button class="text-btn danger" type="button" data-action="remove">Remove</button>
        </div>
      </div>`;
    }).join('');
    if (state.queueTruncated) html += `<div class="queue-window-note">Showing the first ${state.queue.length.toLocaleString()} queue rows so the UI stays fast. The full queue keeps processing in the background.</div>`;
    $('queueList').innerHTML = html;

    $('queueList').querySelectorAll('.queue-thumb img').forEach((img) => img.addEventListener('error', () => { img.style.display = 'none'; }));
    $('queueList').querySelectorAll('.queue-item').forEach((row) => {
      const qid = row.dataset.qid;
      const item = state.queue.find((x) => x.id === qid);
      row.querySelectorAll('[data-action]').forEach((btn) => btn.addEventListener('click', async () => {
        const action = btn.dataset.action;
        try {
          if (action === 'preview') await openQueuePreview(item);
          else if (action === 'retry') {
            if (item.status === 'ingest_error') await api('/api/queue/retry-ingest', { method: 'POST', body: { ids: [qid] } });
            else await api('/api/queue/retry-upload', { method: 'POST', body: { ids: [qid] } });
            await loadQueue();
          } else if (action === 'retry-delete') {
            await api('/api/queue/retry-source-delete', { method: 'POST', body: { ids: [qid] } });
            await loadQueue();
          } else if (action === 'remove') {
            let discard = false;
            if ((item.source_deleted || item.source_type === 'spool') && item.status !== 'done' && item.stage_path) {
              const blackhole = item.source_type === 'spool';
              discard = confirm(blackhole
                ? 'WARNING: this file lives directly in the Spool. Removing it from the queue will also delete that spool file. Continue?'
                : 'WARNING: the source was already removed. The D: staged file may be the only exact local copy. Remove it from the queue and delete that safe copy?');
              if (!discard) return;
            } else if (!confirm(`Remove ${item.name} from the queue?`)) return;
            await api('/api/queue/remove', { method: 'POST', body: { ids: [qid], discard_safe_copy: discard } });
            await loadQueue();
          }
        } catch (e) { toast(e.message, true); }
      }));
    });
  }

  async function cleanSpool() {
    const buttons = [$('cleanSpoolBtn'), $('cleanSpoolInlineBtn')].filter(Boolean);
    const original = buttons.map((b) => b.textContent);
    buttons.forEach((b) => { b.disabled = true; b.textContent = 'Scanning Spool…'; });
    if ($('spoolScanStatus')) $('spoolScanStatus').textContent = 'Recursively scanning folders and waiting briefly for in-progress copies to settle…';
    try {
      const data = await api('/api/spool/clean', { method: 'POST', body: { start_upload: true } });
      const scan = data.scan || {};
      const eligibleQueued = Number(data.eligible_queued || 0);
      renderQueueSummary(data.summary || {});
      renderTransfer(data.transfer || {});
      const bits = [
        `${Number(scan.media_seen || 0).toLocaleString()} media seen`,
        `${formatBytes(scan.bytes_seen || 0)}`,
        `${Number(scan.added || 0).toLocaleString()} newly queued`,
      ];
      if (scan.already_queued) bits.push(`${Number(scan.already_queued).toLocaleString()} already queued`);
      if (scan.stabilized_existing) bits.push(`${Number(scan.stabilized_existing).toLocaleString()} existing rows refreshed`);
      if (eligibleQueued) bits.push(`${eligibleQueued.toLocaleString()} waiting for Telegram`);
      if (scan.already_uploaded) bits.push(`${Number(scan.already_uploaded).toLocaleString()} already clouded`);
      if (scan.unsettled) bits.push(`${Number(scan.unsettled).toLocaleString()} still copying / unsettled`);
      if ($('spoolScanStatus')) $('spoolScanStatus').textContent = `${bits.join(' · ')} · ${Number(scan.folders || 0).toLocaleString()} folders · ${scan.elapsed_ms || 0} ms`;

      if (scan.added) {
        toast(data.transfer_started
          ? `Found ${scan.added} new spool media. Telegram drain started automatically.`
          : (data.transfer_note || `Found ${scan.added} new spool media and added it to the cloud queue.`));
      } else if (eligibleQueued) {
        toast(data.transfer_started
          ? `No new media discovered. ${eligibleQueued.toLocaleString()} files are already queued. Starting Telegram pipeline…`
          : (data.transfer_note || `No new media discovered. ${eligibleQueued.toLocaleString()} files are waiting for Telegram.`));
      } else if (scan.unsettled) {
        toast(`No stable new media yet. ${scan.unsettled} file(s) still look like they are being copied; run Clean Spool again when finished.`);
      } else if (!Number(scan.media_seen || 0)) {
        toast('Spool is empty. Nothing is waiting for Telegram.');
      } else {
        toast('No new media discovered. Nothing is waiting for Telegram.');
      }
      await loadQueue();
      setTab('queue');
    } catch (e) {
      if ($('spoolScanStatus')) $('spoolScanStatus').textContent = `Scan failed: ${e.message}`;
      toast(e.message, true);
    } finally {
      buttons.forEach((b, i) => { b.disabled = false; b.textContent = original[i]; });
    }
  }

  async function startTransfer() {
    try {
      const data = await api('/api/transfer/start', { method: 'POST', body: {} });
      renderTransfer(data.transfer || {});
      const eligible = Number(data.eligible_queued || state.queueSummary?.upload_eligible?.count || 0);
      toast(eligible ? `Starting cloud pipeline · ${eligible.toLocaleString()} eligible files` : 'Telegram upload started.');
      setTab('queue');
    } catch (e) { toast(e.message, true); }
  }

  function schedulePoll(delay = 1200) {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(pollStatus, delay);
  }

  async function pollStatus() {
    try {
      const data = await loadQueue();
      const indexPromise = state.iphone.connected ? loadIndexStatus(true).catch(() => null) : Promise.resolve(null);
      const busy = !!data.ingest?.running || !!data.compressor?.running || !!data.transfer?.running || !!state.index?.running;
      if (busy || state.queue.some((x) => ['queued','staging','compressing','uploading','uploaded_pending_verify','verified_pending_cleanup'].includes(x.status))) {
        await loadStorage().catch(() => {});
      }
      await indexPromise;
      schedulePoll(busy ? 700 : 2200);
    } catch (_) {
      schedulePoll(3000);
    }
  }

  function clearPreviewPoll() {
    if (state.previewTimer) clearTimeout(state.previewTimer);
    state.previewTimer = null;
  }

  function previewMeta(item) {
    return `${item.kind || 'media'} · ${formatBytes(item.size || item.stage_size || 0)} · ${formatDate(item.modified)}`;
  }

  async function openIphonePreview(item) {
    state.previewItem = { ...item, previewSource: 'iphone' };
    clearPreviewPoll();
    $('previewTitle').textContent = item.name;
    $('previewMeta').textContent = previewMeta(item);
    $('previewStage').innerHTML = item.kind === 'audio'
      ? '<div class="preview-loading">Fetching audio preview…</div>'
      : `<img src="${thumbUrlForIphone(item)}" alt="Preview"><div class="preview-loading">Fetching full preview / first video frame…</div>`;
    $('previewProgress').classList.remove('hidden');
    $('previewProgressText').textContent = 'Fetching full preview from iPhone…';
    $('previewProgressBar').style.width = '0%';
    $('previewKeepBtn').classList.remove('hidden');
    $('previewMoveBtn').classList.remove('hidden');
    $('previewDialog').showModal();
    try {
      const data = await api('/api/preview/iphone', { method: 'POST', body: { path: item.relative_path, name: item.name, size: item.size } });
      await watchPreviewJob(data.job);
    } catch (e) {
      $('previewStage').innerHTML = `<div class="preview-loading">${esc(e.message)}</div>`;
      $('previewProgress').classList.add('hidden');
    }
  }

  async function watchPreviewJob(job) {
    if (!job) return;
    if (!$('previewDialog').open) return;
    if (job.status === 'error') {
      $('previewStage').innerHTML = `<div class="preview-loading">${esc(job.error || 'Preview failed.')}</div>`;
      $('previewProgress').classList.add('hidden');
      return;
    }
    const pct = Number(job.pct || 0);
    $('previewProgressText').textContent = `${job.phase || 'Preparing'} · ${formatBytes(job.bytes)} / ${formatBytes(job.total)}`;
    $('previewProgressBar').style.width = `${Math.max(0, Math.min(100, pct))}%`;
    if (job.status === 'ready') {
      $('previewProgress').classList.add('hidden');
      renderPreviewMedia(state.previewItem, job.media_url, job.thumb_url);
      return;
    }
    state.previewTimer = setTimeout(async () => {
      try {
        const data = await api(`/api/preview/status/${encodeURIComponent(job.id)}`);
        await watchPreviewJob(data.job);
      } catch (e) {
        $('previewStage').innerHTML = `<div class="preview-loading">${esc(e.message)}</div>`;
      }
    }, 600);
  }

  function renderPreviewMedia(item, mediaUrl, thumbUrl) {
    const kind = item?.kind || 'other';
    if (kind === 'video') {
      const poster = thumbUrl ? ` poster="${esc(thumbUrl)}"` : '';
      $('previewStage').innerHTML = `<video controls preload="metadata"${poster}><source src="${esc(mediaUrl || '')}"></video>${thumbUrl ? `<img class="video-fallback hidden" src="${esc(thumbUrl)}" alt="First frame">` : ''}`;
      const vid = $('previewStage').querySelector('video');
      const fallback = $('previewStage').querySelector('.video-fallback');
      if (vid && fallback) vid.addEventListener('error', () => { vid.classList.add('hidden'); fallback.classList.remove('hidden'); });
    } else if (kind === 'photo') {
      const src = thumbUrl || mediaUrl;
      $('previewStage').innerHTML = src ? `<img src="${esc(src)}" alt="${esc(item?.name || 'Photo preview')}">` : '<div class="preview-loading">No browser-compatible preview.</div>';
    } else if (kind === 'audio') {
      $('previewStage').innerHTML = mediaUrl ? `<audio controls src="${esc(mediaUrl)}"></audio>` : '<div class="preview-loading">No audio preview.</div>';
    } else {
      $('previewStage').innerHTML = '<div class="preview-loading">Preview unavailable.</div>';
    }
  }

  async function openQueuePreview(item) {
    if (!item) return;
    state.previewItem = { ...item, previewSource: 'queue' };
    clearPreviewPoll();
    $('previewTitle').textContent = item.name;
    $('previewMeta').textContent = previewMeta(item);
    $('previewStage').innerHTML = '<div class="preview-loading">Loading preview…</div>';
    $('previewProgress').classList.add('hidden');
    $('previewKeepBtn').classList.add('hidden');
    $('previewMoveBtn').classList.add('hidden');
    $('previewDialog').showModal();
    try {
      const data = await api(`/api/preview/queue/${encodeURIComponent(item.id)}`);
      if (data.ready) renderPreviewMedia(item, data.media_url, data.thumb_url);
      else if (data.job) await watchPreviewJob(data.job);
    } catch (e) {
      $('previewStage').innerHTML = `<div class="preview-loading">${esc(e.message)}</div>`;
    }
  }

  async function addPreviewItem(deleteSource) {
    const item = state.previewItem;
    if (!item || item.previewSource !== 'iphone') return;
    await queueIphoneItems([item], deleteSource);
    $('previewDialog').close();
  }

  async function collectDroppedFiles(dataTransfer) {
    const output = [];
    const items = Array.from(dataTransfer.items || []);
    if (!items.length) return Array.from(dataTransfer.files || []).map((file) => ({ file, path: file.webkitRelativePath || file.name }));

    async function readEntries(reader) {
      const all = [];
      while (true) {
        const batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
        if (!batch.length) break;
        all.push(...batch);
      }
      return all;
    }

    async function walk(entry, prefix = '') {
      if (!entry) return;
      if (entry.isFile) {
        const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
        output.push({ file, path: prefix ? `${prefix}/${file.name}` : file.name });
      } else if (entry.isDirectory) {
        const next = prefix ? `${prefix}/${entry.name}` : entry.name;
        const entries = await readEntries(entry.createReader());
        for (const child of entries) await walk(child, next);
      }
    }

    let usedEntries = false;
    for (const item of items) {
      const entry = item.webkitGetAsEntry?.();
      if (entry) { usedEntries = true; await walk(entry, ''); }
    }
    if (!usedEntries) return Array.from(dataTransfer.files || []).map((file) => ({ file, path: file.webkitRelativePath || file.name }));
    return output;
  }

  function isSupportedMedia(file) {
    return /\.(jpg|jpeg|heic|heif|png|gif|webp|bmp|tif|tiff|dng|mov|mp4|m4v|3gp|avi|mkv|mts|m2ts|mp3|m4a|aac|wav|flac|alac|aiff|aif)$/i.test(file.name || '');
  }

  function uploadDropFile(entry, index, total) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      const form = new FormData();
      form.append('file', entry.file, entry.file.name);
      form.append('relative_path', entry.path || entry.file.name);
      xhr.open('POST', '/api/local/drop');
      xhr.setRequestHeader('X-Bridge-Token', token);
      xhr.upload.onprogress = (ev) => {
        if (!ev.lengthComputable) return;
        const pct = ev.loaded / ev.total * 100;
        $('dropProgressText').textContent = `${index + 1}/${total} · ${entry.file.name} · ${Math.round(pct)}%`;
        $('dropProgressBar').style.width = `${pct}%`;
      };
      xhr.onerror = () => reject(new Error(`Upload failed for ${entry.file.name}.`));
      xhr.onload = () => {
        let data = {};
        try { data = JSON.parse(xhr.responseText || '{}'); } catch (_) {}
        if (xhr.status >= 200 && xhr.status < 300 && data.ok !== false) resolve(data);
        else reject(new Error(data.error || `Could not add ${entry.file.name}.`));
      };
      xhr.send(form);
    });
  }

  async function handleDrop(ev) {
    ev.preventDefault();
    dragDepth = 0;
    $('dropOverlay').classList.add('hidden');
    $('dropZone').classList.remove('dragging');
    let entries = await collectDroppedFiles(ev.dataTransfer);
    entries = entries.filter((x) => isSupportedMedia(x.file));
    if (!entries.length) return toast('No supported media files were dropped.', true);
    $('dropProgress').classList.remove('hidden');
    $('dropProgressBar').style.width = '0%';
    let ok = 0;
    try {
      for (let i = 0; i < entries.length; i++) {
        await uploadDropFile(entries[i], i, entries.length);
        ok++;
      }
      toast(`Added ${ok} media file${ok === 1 ? '' : 's'} directly to the D: spool. Drag/drop originals were kept.`);
      await loadQueue();
      setTab('queue');
    } catch (e) {
      toast(`${ok} added before error: ${e.message}`, true);
      await loadQueue().catch(() => {});
    } finally {
      $('dropProgress').classList.add('hidden');
    }
  }

  async function checkTelegram(showToast = false) {
    try {
      const data = await api('/api/telegram/status');
      state.telegram = { ...state.telegram, ...data, target_ready: !!data.target_peer_id };
      renderUploadMode(data.upload_mode || state.telegram.upload_mode || 'media');
      if ($('envPathLabel') && data.credentials_env_path) $('envPathLabel').textContent = data.credentials_env_path;
      if ($('envStatus')) $('envStatus').textContent = data.credentials_from_env ? '✓ API credentials loaded from .env' : '.env exists but API ID/hash are still blank';
      if ($('phoneInput') && !$('phoneInput').value && data.phone_hint) $('phoneInput').value = data.phone_hint;
      renderPills();
      if (data.authorized) {
        $('telegramLoginStatus').textContent = `Logged in${data.user?.name ? ` as ${data.user.name}` : ''}${data.target ? ` · target: ${data.target}` : ''}.`;
        if (showToast) toast('Telegram connection is working.');
      } else {
        $('telegramLoginStatus').textContent = data.configured ? 'API credentials saved; Telegram login is still needed.' : 'API credentials are not configured yet.';
      }
      return data;
    } catch (e) {
      $('telegramLoginStatus').textContent = e.message;
      if (showToast) toast(e.message, true);
      throw e;
    }
  }

  async function findDialogs() {
    $('dialogList').innerHTML = '<span class="subtle">Loading Telegram chats…</span>';
    try {
      const q = $('targetInput').value.trim() || 'Aljohn Drive';
      const data = await api(`/api/telegram/dialogs?q=${encodeURIComponent(q)}`);
      if (!data.dialogs?.length) {
        $('dialogList').innerHTML = '<span class="subtle">No matching chats found. Paste the invite link above instead.</span>';
        return;
      }
      $('dialogList').innerHTML = data.dialogs.map((d) => `<div class="dialog-item"><strong>${esc(d.name)}</strong><button type="button" class="btn ghost small" data-peer="${esc(String(d.peer_id))}">Use</button></div>`).join('');
      $('dialogList').querySelectorAll('[data-peer]').forEach((btn) => btn.addEventListener('click', async () => {
        try {
          const result = await api('/api/telegram/target', { method: 'POST', body: { peer_id: btn.dataset.peer } });
          state.telegram.target = result.target;
          state.telegram.target_ready = true;
          $('targetInput').value = result.target;
          renderPills();
          toast(`Cloud target set to ${result.target}.`);
        } catch (e) { toast(e.message, true); }
      }));
    } catch (e) {
      $('dialogList').innerHTML = `<span class="subtle">${esc(e.message)}</span>`;
      toast(e.message, true);
    }
  }

  function bindEvents() {
    document.querySelectorAll('.tab').forEach((btn) => btn.addEventListener('click', () => setTab(btn.dataset.tab)));

    $('refreshBrowseBtn').addEventListener('click', () => {
      if (state.viewMode === 'current') loadBrowse(state.currentPath || state.defaultPath, { refreshLive: true }).catch((e) => toast(e.message, true));
      else loadIndexView(state.viewMode, true).catch((e) => toast(e.message, true));
    });
    $('refreshQueueBtn').addEventListener('click', () => loadQueue().catch((e) => toast(e.message, true)));
    $('scanAllBtn').addEventListener('click', startIndexScan);
    $('scanAllInlineBtn').addEventListener('click', startIndexScan);
    $('stopScanBtn').addEventListener('click', stopIndexScan);
    $('clearIndexBtn').addEventListener('click', clearIndexCache);
    $('openExplorerBtn').addEventListener('click', async () => {
      try { await api('/api/iphone/open', { method: 'POST', body: { path: state.currentPath } }); }
      catch (e) { toast(e.message, true); }
    });
    $('backBtn').addEventListener('click', () => {
      if (state.historyIndex <= 0 || ['bigfiles', 'bigfolders'].includes(state.viewMode)) return;
      state.historyIndex--;
      loadBrowse(state.history[state.historyIndex]).then(updateNavButtons).catch((e) => toast(e.message, true));
    });
    $('forwardBtn').addEventListener('click', () => {
      if (state.historyIndex >= state.history.length - 1 || ['bigfiles', 'bigfolders'].includes(state.viewMode)) return;
      state.historyIndex++;
      loadBrowse(state.history[state.historyIndex]).then(updateNavButtons).catch((e) => toast(e.message, true));
    });
    $('homeBtn').addEventListener('click', () => navigateTo(state.defaultPath || '', 'push').catch((e) => toast(e.message, true)));
    $('upBtn').addEventListener('click', () => {
      const parts = state.currentPath.split('\\').filter(Boolean); parts.pop();
      navigateTo(parts.join('\\'), 'push').catch((e) => toast(e.message, true));
    });

    $('currentFolderViewBtn').addEventListener('click', () => loadBrowse(state.currentPath || state.defaultPath).catch((e) => toast(e.message, true)));
    $('bigFilesViewBtn').addEventListener('click', () => loadIndexView('bigfiles', true).catch((e) => toast(e.message, true)));
    $('bigFoldersViewBtn').addEventListener('click', () => loadIndexView('bigfolders', true).catch((e) => toast(e.message, true)));
    $('loadMoreBtn').addEventListener('click', () => loadIndexView(state.viewMode, false).catch((e) => toast(e.message, true)));

    $('fileSearch').addEventListener('input', () => {
      if (state.viewMode === 'current') { renderFiles(); updateSelectionBar(); return; }
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(() => loadIndexView(state.viewMode, true).catch((e) => toast(e.message, true)), 260);
    });
    $('typeFilter').addEventListener('change', () => {
      if (state.viewMode === 'current') { renderFiles(); updateSelectionBar(); }
      else loadIndexView(state.viewMode, true).catch((e) => toast(e.message, true));
    });
    $('sortBy').addEventListener('change', () => {
      if (state.viewMode === 'current') { renderFiles(); updateSelectionBar(); }
      else loadIndexView(state.viewMode, true).catch((e) => toast(e.message, true));
    });
    $('deepSearchBtn').addEventListener('click', () => enableDeepSearch(state.viewMode !== 'deep').catch((e) => toast(e.message, true)));
    $('largestBtn').addEventListener('click', () => {
      $('sortBy').value = 'size-desc';
      if (state.viewMode === 'current') { renderFiles(); updateSelectionBar(); }
      else loadIndexView(state.viewMode, true).catch((e) => toast(e.message, true));
    });
    $('selectAllVisible').addEventListener('change', (ev) => {
      filteredItems().forEach((it) => setSelectedItem(it, ev.target.checked));
      renderFiles();
    });

    $('keepSelectedBtn').addEventListener('click', () => queueIphoneSelection(false).catch((e) => toast(e.message, true)));
    $('moveSelectedBtn').addEventListener('click', () => queueIphoneSelection(true).catch((e) => toast(e.message, true)));
    $('queueFolderBtn').addEventListener('click', () => {
      if (!state.currentPath) return toast('Open an iPhone media folder first.');
      queueIphoneSelection(true, [state.currentPath]).catch((e) => toast(e.message, true));
    });
    $('queueRecursiveBtn').addEventListener('click', async () => {
      if (!hasFullIndex()) return toast('Scan the whole iPhone first so this bulk action can resolve every file from cache.', true);
      const cache = state.index.cache || {};
      if (!confirm(`Move ALL ${Number(cache.media_count || 0).toLocaleString()} indexed media (${formatBytes(cache.media_bytes || 0)}) to D: and free each iPhone original after its D: copy verifies?`)) return;
      try { await queueIphoneSelection(true, [state.defaultPath]); }
      catch (e) { toast(e.message, true); }
    });

    $('addPcBtn').addEventListener('click', () => nativePick({ deleteSource: false, mode: 'files' }).catch((e) => toast(e.message, true)));
    $('addFolderBtn').addEventListener('click', () => nativePick({ deleteSource: false, mode: 'folder' }).catch((e) => toast(e.message, true)));
    $('moveUsbBtn').addEventListener('click', () => nativePick({ deleteSource: true, mode: 'files' }).catch((e) => toast(e.message, true)));
    $('queueAddPcBtn').addEventListener('click', () => nativePick({ deleteSource: false, mode: 'files' }).catch((e) => toast(e.message, true)));
    $('cleanSpoolBtn').addEventListener('click', cleanSpool);
    $('cleanSpoolInlineBtn').addEventListener('click', cleanSpool);
    $('openSpoolQueueBtn').addEventListener('click', async () => {
      try { await api('/api/storage/open', { method: 'POST', body: {} }); }
      catch (e) { toast(e.message, true); }
    });

    document.querySelectorAll('[data-queue-filter]').forEach((btn) => btn.addEventListener('click', () => {
      state.queueFilter = btn.dataset.queueFilter;
      document.querySelectorAll('[data-queue-filter]').forEach((x) => x.classList.toggle('active', x === btn));
      renderQueue();
    }));
    $('retryErrorsBtn').addEventListener('click', async () => {
      const ingestIds = state.queue.filter((x) => x.status === 'ingest_error').map((x) => x.id);
      const uploadIds = state.queue.filter((x) => ['upload_error','compression_error','verify_error','cleanup_error','skipped_oversize'].includes(x.status)).map((x) => x.id);
      try {
        if (ingestIds.length) await api('/api/queue/retry-ingest', { method: 'POST', body: { ids: ingestIds } });
        if (uploadIds.length) await api('/api/queue/retry-upload', { method: 'POST', body: { ids: uploadIds } });
        if (!ingestIds.length && !uploadIds.length) return toast('No pipeline errors/skips to retry.');
        await loadQueue(); toast('Pipeline errors reset for retry.');
      } catch (e) { toast(e.message, true); }
    });
    $('clearDoneBtn').addEventListener('click', async () => {
      try { await api('/api/queue/clear-done', { method: 'POST', body: {} }); await loadQueue(); }
      catch (e) { toast(e.message, true); }
    });
    $('startUploadBtn').addEventListener('click', startTransfer);
    $('stopTransferBtn').addEventListener('click', async () => {
      try {
        const data = await api('/api/transfer/stop', { method: 'POST', body: { run_id: state.transfer?.run_id || null } });
        renderTransfer(data.transfer);
        toast(data.stop_accepted ? 'Stopping safely…' : 'That pipeline run is already idle.');
      }
      catch (e) { toast(e.message, true); }
    });

    document.querySelectorAll('input[name="uploadMode"]').forEach((radio) => radio.addEventListener('change', async () => {
      if (!radio.checked) return;
      try {
        const data = await api('/api/settings/upload-mode', { method: 'POST', body: { mode: radio.value } });
        state.telegram.upload_mode = data.upload_mode;
        renderUploadMode(data.upload_mode);
        if (data.upload_mode === 'media') toast('Media mode selected: Telegram-style gallery previews. Photos may be recompressed.');
        else if (data.upload_mode === 'smart') toast('Smart mode selected: native videos/audio + exact original photos.');
        else toast('Original File mode selected: exact bytes for everything.');
      } catch (e) { toast(e.message, true); renderUploadMode(state.telegram.upload_mode || 'media'); }
    }));

    $('saveStorageBtn').addEventListener('click', async () => {
      try {
        const data = await api('/api/settings/storage', { method: 'POST', body: { spool_root: $('spoolRoot').value.trim(), keep_spool_after_upload: $('keepSpool').checked } });
        renderStorage(data.storage); toast('Storage settings saved.');
      } catch (e) { toast(e.message, true); }
    });
    $('openSpoolBtn').addEventListener('click', async () => {
      try { await api('/api/storage/open', { method: 'POST', body: {} }); }
      catch (e) { toast(e.message, true); }
    });

    const pipelinePayload = () => ({
      auto_spool_watch_enabled: $('autoSpoolWatch').checked,
      auto_spool_watch_seconds: Number($('autoWatchSeconds').value || 5),
      auto_start_upload: $('autoStartUpload').checked,
      compress_oversize_videos: $('compressOversize').checked,
      telegram_limit_mib: Number($('telegramLimit').value || 2000),
      upload_workers: Number($('uploadWorkers').value || 3),
      prioritize_large_first: $('prioritizeLarge').checked,
      photo_album_size: Number($('photoAlbumSize').value || 10),
      sweeper_enabled: $('sweeperEnabled').checked,
      human_readable_video_filenames: $('humanVideoFilenames').checked,
      include_recording_datetime_caption: $('recordingCaption').checked,
    });
    $('compressOversize').addEventListener('change', async () => {
      const wanted = $('compressOversize').checked;
      const confirmed = await savePipelineSettings({ compress_oversize_videos: wanted }, wanted ? 'Video compression enabled.' : 'Video compression disabled.');
      if (!confirmed) $('compressOversize').checked = !!state.pipeline.compress_oversize_videos;
    });
    $('savePipelineBtn').addEventListener('click', async () => {
      await savePipelineSettings(pipelinePayload());
    });
    $('sweepNowBtn').addEventListener('click', async () => {
      try {
        const data = await api('/api/sweeper/run', { method: 'POST', body: {} });
        renderQueueSummary(data.queue || {}); renderStorage(data.storage || state.storage || {});
        toast(`Sweeper: ${data.sweep.deleted || 0} file(s) deleted · ${formatBytes(data.sweep.bytes_freed || 0)} freed${data.sweep.errors ? ` · ${data.sweep.errors} error(s)` : ''}.`, !!data.sweep.errors);
        await loadQueue();
      } catch (e) { toast(e.message, true); }
    });
    $('openEnvBtn').addEventListener('click', async () => {
      try { const data = await api('/api/storage/open-env', { method: 'POST', body: {} }); toast(`Opened ${data.path || '.env'} in Notepad.`); }
      catch (e) { toast(e.message, true); }
    });

    $('saveApiBtn').addEventListener('click', async () => {
      try {
        const apiId = $('apiId').value.trim(); const apiHash = $('apiHash').value.trim();
        if (!apiId || !apiHash) return toast('Enter both API ID and API hash.', true);
        const data = await api('/api/telegram/api', { method: 'POST', body: { api_id: apiId, api_hash: apiHash } });
        state.telegram.configured = true; $('apiHash').value = '';
        $('telegramLoginStatus').textContent = data.authorized ? 'API saved and Telegram session is already authorized.' : 'API credentials saved. Continue with your phone number.';
        renderPills(); if ($('envStatus')) $('envStatus').textContent = '✓ API credentials loaded from .env'; toast('Telegram API credentials saved to D:\\TelegramMediaCloud\\.env.');
      } catch (e) { toast(e.message, true); }
    });
    $('sendCodeBtn').addEventListener('click', async () => {
      const btn = $('sendCodeBtn');
      try {
        btn.disabled = true; btn.textContent = 'Sending…';
        const data = await api('/api/telegram/send-code', { method: 'POST', body: { phone: $('phoneInput').value.trim() } });
        $('telegramLoginStatus').textContent = data.message || 'Code sent.'; $('codeInput').focus(); toast('Telegram login code sent.');
      } catch (e) { toast(e.message, true); }
      finally { btn.disabled = false; btn.textContent = 'Send login code'; }
    });
    $('signInBtn').addEventListener('click', async () => {
      try {
        const data = await api('/api/telegram/sign-in', { method: 'POST', body: { code: $('codeInput').value.trim() } });
        if (data.needs_password) { $('passwordBlock').classList.remove('hidden'); $('passwordInput').focus(); $('telegramLoginStatus').textContent = data.message; }
        else { $('telegramLoginStatus').textContent = `Logged in as ${data.name || 'Telegram user'}.`; state.telegram.configured = true; toast('Telegram login successful.'); await findDialogs(); }
      } catch (e) { toast(e.message, true); }
    });
    $('passwordBtn').addEventListener('click', async () => {
      try {
        const data = await api('/api/telegram/password', { method: 'POST', body: { password: $('passwordInput').value } });
        $('passwordInput').value = ''; $('passwordBlock').classList.add('hidden'); $('telegramLoginStatus').textContent = `Logged in as ${data.name || 'Telegram user'}.`; toast('Telegram login successful.'); await findDialogs();
      } catch (e) { toast(e.message, true); }
    });
    $('findDialogsBtn').addEventListener('click', findDialogs);
    $('useTargetBtn').addEventListener('click', async () => {
      try {
        const result = await api('/api/telegram/target', { method: 'POST', body: { value: $('targetInput').value.trim() || 'Aljohn Drive' } });
        state.telegram.target = result.target; state.telegram.target_ready = true; $('targetInput').value = result.target; renderPills(); toast(`Cloud target set to ${result.target}.`);
      } catch (e) { toast(e.message, true); }
    });
    $('checkTelegramBtn').addEventListener('click', () => checkTelegram(true));

    $('closePreviewBtn').addEventListener('click', () => $('previewDialog').close());
    $('previewDialog').addEventListener('close', clearPreviewPoll);
    $('previewKeepBtn').addEventListener('click', () => addPreviewItem(false).catch((e) => toast(e.message, true)));
    $('previewMoveBtn').addEventListener('click', () => addPreviewItem(true).catch((e) => toast(e.message, true)));

    // Global browser drag-and-drop. Browser security intentionally cannot delete the original source path.
    window.addEventListener('dragenter', (ev) => { ev.preventDefault(); dragDepth++; $('dropOverlay').classList.remove('hidden'); $('dropZone').classList.add('dragging'); });
    window.addEventListener('dragover', (ev) => { ev.preventDefault(); });
    window.addEventListener('dragleave', (ev) => { ev.preventDefault(); dragDepth = Math.max(0, dragDepth - 1); if (!dragDepth) { $('dropOverlay').classList.add('hidden'); $('dropZone').classList.remove('dragging'); } });
    window.addEventListener('drop', handleDrop);
    $('dropZone').addEventListener('click', () => nativePick({ deleteSource: false, mode: 'files' }).catch((e) => toast(e.message, true)));
  }

  bindEvents();
  bootstrap().catch((e) => toast(e.message, true));
})();
