// AdminContent AI tagger (ONNX / WD Tagger) settings, custom model management, and testing
(function () {
    const WD_FALLBACK_CONFIG = {
        batch_size: 1,
        temperature: 1.0,
        input_size: 448,
        input_layout: 'nhwc',
        color_space: 'bgr',
        resize_mode: 'pad_white',
        interpolation: 'bicubic',
        normalization: 'none_255',
        norm_mean: [0.5, 0.5, 0.5],
        norm_std: [0.5, 0.5, 0.5],
        output_activation: 'none',
        output_index: 0
    };

    const WD_NUMERIC_PARAMS = {
        batch_size: { id: 'wd-param-batch-size', type: 'int', min: 1, max: 64, fallback: 1 },
        temperature: { id: 'wd-param-temperature', type: 'float', min: 0.05, max: 5.0, fallback: 1.0, decimals: 4 },
        input_size: { id: 'wd-param-input-size', type: 'int', min: 64, max: 2048, fallback: 448 },
        output_index: { id: 'wd-param-output-index', type: 'int', min: 0, max: 15, fallback: 0 }
    };

    const WD_SELECT_PARAMS = {
        input_layout: 'wd-param-input-layout',
        color_space: 'wd-param-color-space',
        resize_mode: 'wd-param-resize-mode',
        interpolation: 'wd-param-interpolation',
        normalization: 'wd-param-normalization',
        output_activation: 'wd-param-output-activation'
    };

    const WD_VEC3_PARAMS = {
        norm_mean: { prefix: 'wd-param-norm-mean-', min: -10.0, max: 10.0, fallback: [0.5, 0.5, 0.5], decimals: 6 },
        norm_std: { prefix: 'wd-param-norm-std-', min: 0.001, max: 10.0, fallback: [0.5, 0.5, 0.5], decimals: 6 }
    };

    const WEIGHT_EXTS = ['.data', '.onnx_data', '.pb', '.bin', '.weights'];
    const LABEL_EXTS = ['.csv', '.json', '.txt'];
    const CONFIG_JSON_NAMES = ['config.json', 'preprocessor_config.json', 'model_config.json'];

    function clampNumber(rawVal, { type = 'float', min, max, fallback, decimals = 4 }) {
        const num = (rawVal === '' || rawVal === null || rawVal === undefined) ? NaN : Number(rawVal);
        const base = Number.isFinite(num) ? (type === 'int' ? Math.round(num) : num) : fallback;
        const clamped = Math.max(min, Math.min(max, base));
        return type === 'int' ? clamped : Number(clamped.toFixed(decimals));
    }

    function classifyUploadRole(filename) {
        const lower = (filename || '').toLowerCase();
        if (CONFIG_JSON_NAMES.includes(lower)) return 'config';
        if (lower.endsWith('.onnx')) return 'model';
        if (LABEL_EXTS.some(ext => lower.endsWith(ext))) return 'labels';
        if (WEIGHT_EXTS.some(ext => lower.endsWith(ext))) return 'weights';
        return 'other';
    }

    Object.assign(AdminContent.prototype, {
        initWDAdvancedControls() {
            if (!this.wdModelsMap) {
                this.wdModelsMap = new Map();
            }
            if (!this.wdLocalModelsMap) {
                this.wdLocalModelsMap = new Map();
            }
            if (!this.wdExternalModelsMap) {
                this.wdExternalModelsMap = new Map();
            }

            if (!this.wdParamSelects) {
                this.wdParamSelects = {};
                for (const [paramKey, elemId] of Object.entries(WD_SELECT_PARAMS)) {
                    const el = document.getElementById(elemId);
                    if (el) {
                        this.wdParamSelects[paramKey] = new CustomSelect(el);
                        if (paramKey === 'normalization') {
                            el.addEventListener('change', (e) => {
                                this._toggleCustomNormRow(e.detail?.value || this.wdParamSelects.normalization.getValue());
                            });
                        }
                    }
                }
            }

            this.initWDExternalControls();

            if (!this.wdAdvancedEventsBound) {
                this.wdAdvancedEventsBound = true;

                document.querySelectorAll('.wd-param-reset-btn').forEach(btn => {
                    btn.addEventListener('click', () => this.resetSingleWDParam(btn.dataset.param));
                });

                const resetAllBtn = document.getElementById('wd-reset-model-defaults-btn');
                if (resetAllBtn) {
                    resetAllBtn.addEventListener('click', () => this.resetAllWDParams());
                }

                const testBtn = document.getElementById('test-ai-tagger-btn');
                if (testBtn) {
                    testBtn.addEventListener('click', () => this.testAITaggerModel());
                }

                this.initCustomModelUploader();
            }
        },

        initWDExternalControls() {
            const providerEl = document.getElementById('wd-external-provider');
            if (providerEl && !this.wdExternalProviderSelect) {
                this.wdExternalProviderSelect = new CustomSelect(providerEl);
                providerEl.addEventListener('change', () => this.updateExternalModeUI());
            }

            const formatEl = document.getElementById('wd-external-request-format');
            if (formatEl && !this.wdExternalFormatSelect) {
                this.wdExternalFormatSelect = new CustomSelect(formatEl);
                formatEl.addEventListener('change', () => this._updateExternalGenericFormatUI());
            }

            if (!this.wdExternalEventsBound) {
                this.wdExternalEventsBound = true;
                const enabledEl = document.getElementById('wd-external-enabled');
                if (enabledEl) {
                    enabledEl.addEventListener('change', () => this.updateExternalModeUI());
                }
                const testConnBtn = document.getElementById('wd-external-test-btn');
                if (testConnBtn) {
                    testConnBtn.addEventListener('click', () => this.testExternalConnection());
                }
            }
        },

        _isExternalEnabled() {
            const el = document.getElementById('wd-external-enabled');
            return Boolean(el && el.checked);
        },

        _getExternalProvider() {
            return this.wdExternalProviderSelect ? this.wdExternalProviderSelect.getValue() : 'blombooru_tagger';
        },

        _updateExternalGenericFormatUI() {
            const fmt = this.wdExternalFormatSelect ? this.wdExternalFormatSelect.getValue() : 'multipart';
            const uriRow = document.getElementById('wd-external-base64-uri-row');
            if (uriRow) uriRow.style.display = fmt === 'json_base64' ? 'block' : 'none';
        },

        _rebuildWDModelSelect(modelsMap, preferredModel) {
            this.wdModelsMap = modelsMap;
            const modelsList = Array.from(modelsMap.values());
            const dropdown = document.getElementById('wd-model-dropdown');
            if (dropdown) {
                dropdown.innerHTML = '';
                modelsList.forEach(model => {
                    const opt = document.createElement('div');
                    opt.className = 'custom-select-option px-3 py-2 cursor-pointer hover:surface text-xs';
                    opt.dataset.value = model.id;
                    opt.dataset.display = model.display_name || model.id;
                    if (model.is_custom) opt.dataset.icon = 'wrench';
                    opt.textContent = model.display_name || model.id;
                    dropdown.appendChild(opt);
                });
            }

            const modelSelectEl = document.getElementById('wd-model-select');
            if (modelSelectEl) {
                if (this.wdModelSelect) this.wdModelSelect.destroy();
                this.wdModelSelect = new CustomSelect(modelSelectEl);
                if (!this.wdModelSelectChangeBound) {
                    this.wdModelSelectChangeBound = true;
                    modelSelectEl.addEventListener('change', (e) => {
                        const val = e.detail?.value || this.wdModelSelect.getValue();
                        if (this._isExternalEnabled()) {
                            this.wdExternalModelName = val || '';
                        } else {
                            this.wdLocalModelName = val || '';
                        }
                        this.onWDModelSelectionChange(val);
                    });
                }

                if (preferredModel && modelsMap.has(preferredModel)) {
                    this.wdModelSelect.setValue(preferredModel, false);
                } else if (modelsList.length > 0) {
                    this.wdModelSelect.setValue(modelsList[0].id, false);
                    if (this._isExternalEnabled()) {
                        this.wdExternalModelName = modelsList[0].id;
                    } else {
                        this.wdLocalModelName = modelsList[0].id;
                    }
                } else {
                    const valEl = modelSelectEl.querySelector('.custom-select-value');
                    if (valEl) valEl.textContent = preferredModel || '';
                    modelSelectEl.dataset.value = preferredModel || '';
                }
            }
        },

        async updateExternalModeUI() {
            const isExternal = this._isExternalEnabled();
            const provider = this._getExternalProvider();
            const supportsModels = !isExternal || provider === 'blombooru_tagger';

            const enabledEl = document.getElementById('wd-external-enabled');
            if (enabledEl) enabledEl.setAttribute('aria-expanded', isExternal ? 'true' : 'false');

            const panel = document.getElementById('wd-external-panel');
            if (panel) panel.style.display = isExternal ? 'block' : 'none';

            const genericOpts = document.getElementById('wd-external-generic-options');
            if (genericOpts) genericOpts.style.display = (isExternal && provider === 'generic') ? 'block' : 'none';
            this._updateExternalGenericFormatUI();

            const offlineNotice = document.getElementById('wd-external-offline-notice');
            if (offlineNotice) {
                const showOffline = isExternal && provider === 'blombooru_tagger' && Boolean(this.wdExternalOffline);
                offlineNotice.style.display = showOffline ? 'block' : 'none';
            }

            const modelField = document.getElementById('wd-model-field');
            if (modelField) modelField.style.display = supportsModels ? 'block' : 'none';

            const advDetails = document.getElementById('wd-advanced-details');
            if (advDetails) advDetails.style.display = supportsModels ? 'block' : 'none';

            if (!supportsModels) {
                const actionBtn = document.getElementById('wd-model-action-btn');
                if (actionBtn) actionBtn.style.display = 'none';
                return;
            }

            const targetMap = isExternal ? this.wdExternalModelsMap : this.wdLocalModelsMap;
            const preferred = isExternal ? this.wdExternalModelName : this.wdLocalModelName;
            this._rebuildWDModelSelect(targetMap, preferred);

            const activeModel = this.wdModelSelect ? this.wdModelSelect.getValue() : preferred;
            if (activeModel && targetMap.has(activeModel)) {
                await this.onWDModelSelectionChange(activeModel);
            } else {
                const actionBtn = document.getElementById('wd-model-action-btn');
                if (actionBtn) actionBtn.style.display = 'none';
                this.wdModelActionState = null;
            }
        },

        populateExternalSettings(data) {
            const ext = data.external || {};
            const enabledEl = document.getElementById('wd-external-enabled');
            if (enabledEl) enabledEl.checked = Boolean(ext.enabled);

            if (this.wdExternalProviderSelect && ext.provider) {
                this.wdExternalProviderSelect.setValue(ext.provider, false);
            }

            const urlEl = document.getElementById('wd-external-url');
            if (urlEl) urlEl.value = ext.url || '';

            const keyEl = document.getElementById('wd-external-api-key');
            if (keyEl) keyEl.value = ext.api_key || '';

            const timeoutEl = document.getElementById('wd-external-timeout');
            if (timeoutEl) timeoutEl.value = ext.timeout_seconds != null ? ext.timeout_seconds : 60;

            if (this.wdExternalFormatSelect && ext.request_format) {
                this.wdExternalFormatSelect.setValue(ext.request_format, false);
            }

            const fieldEl = document.getElementById('wd-external-image-field');
            if (fieldEl) fieldEl.value = ext.image_field || 'file';

            const headerEl = document.getElementById('wd-external-auth-header');
            if (headerEl) headerEl.value = ext.auth_header || 'Authorization';

            const prefixEl = document.getElementById('wd-external-auth-prefix');
            if (prefixEl) prefixEl.value = ext.auth_prefix !== undefined ? ext.auth_prefix : 'Bearer';

            const dataUriEl = document.getElementById('wd-external-base64-data-uri');
            if (dataUriEl) dataUriEl.checked = Boolean(ext.base64_data_uri);

            const fallbackEl = document.getElementById('wd-external-fallback');
            if (fallbackEl) fallbackEl.checked = Boolean(ext.fallback_to_local);

            this.wdExternalModelName = ext.model_name || '';
            this.wdSavedExternalUrl = ext.url || '';
            this.wdSavedExternalEnabled = Boolean(ext.enabled);
            this.wdExternalOffline = Boolean(data.external_offline);

            this.wdExternalModelsMap.clear();
            const extModels = Array.isArray(data.external_models) ? data.external_models : [];
            extModels.forEach(m => {
                if (m && m.id) this.wdExternalModelsMap.set(m.id, m);
            });
        },

        collectExternalFormValues() {
            const isExternal = this._isExternalEnabled();
            const provider = this._getExternalProvider();
            const urlEl = document.getElementById('wd-external-url');
            const keyEl = document.getElementById('wd-external-api-key');
            const timeoutEl = document.getElementById('wd-external-timeout');
            const fieldEl = document.getElementById('wd-external-image-field');
            const headerEl = document.getElementById('wd-external-auth-header');
            const prefixEl = document.getElementById('wd-external-auth-prefix');
            const dataUriEl = document.getElementById('wd-external-base64-data-uri');
            const fallbackEl = document.getElementById('wd-external-fallback');

            const selectedModel = isExternal && provider === 'blombooru_tagger'
                ? ((this.wdModelSelect ? this.wdModelSelect.getValue() : '') || this.wdExternalModelName || '')
                : (this.wdExternalModelName || '');

            return {
                enabled: isExternal,
                provider,
                url: urlEl ? urlEl.value.trim() : '',
                api_key: keyEl ? keyEl.value : '',
                auth_header: headerEl ? headerEl.value.trim() || 'Authorization' : 'Authorization',
                auth_prefix: prefixEl ? prefixEl.value.trim() : 'Bearer',
                request_format: this.wdExternalFormatSelect ? this.wdExternalFormatSelect.getValue() : 'multipart',
                image_field: fieldEl ? fieldEl.value.trim() || 'file' : 'file',
                base64_data_uri: dataUriEl ? dataUriEl.checked : false,
                model_name: selectedModel,
                timeout_seconds: clampNumber(timeoutEl ? timeoutEl.value : '', { type: 'int', min: 5, max: 600, fallback: 60 }),
                fallback_to_local: fallbackEl ? fallbackEl.checked : false
            };
        },

        async testExternalConnection() {
            const btn = document.getElementById('wd-external-test-btn');
            const statusEl = document.getElementById('wd-external-test-status');
            if (!btn || !statusEl) return;

            const extPayload = this.collectExternalFormValues();
            const origText = btn.textContent;
            btn.disabled = true;
            btn.textContent = window.i18n.t('admin.actions.testing');

            try {
                const res = await fetch('/api/ai-tagger/external/test-connection', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(extPayload)
                });
                const data = await res.json().catch(() => ({}));

                statusEl.innerHTML = '';
                statusEl.style.display = 'block';

                if (res.ok && data.success) {
                    const details = [];
                    if (data.latency_ms != null) {
                        details.push(window.i18n.t('admin.ai_tagger.external_test_latency', { ms: data.latency_ms }));
                    }
                    if (data.worker_info?.provider) {
                        details.push(String(data.worker_info.provider));
                    }
                    if (data.detected_format && data.provider !== 'blombooru_tagger') {
                        details.push(window.i18n.t('admin.ai_tagger.external_test_format', { format: data.detected_format }));
                    }
                    if (Array.isArray(data.remote_models) && data.provider === 'blombooru_tagger') {
                        details.push(window.i18n.t('admin.ai_tagger.external_test_models', { count: data.remote_models.length }));
                        this.wdExternalModelsMap.clear();
                        data.remote_models.forEach(m => {
                            if (m && m.id) this.wdExternalModelsMap.set(m.id, m);
                        });
                        this.wdExternalOffline = false;
                        await this.updateExternalModeUI();
                    }

                    const baseMsg = window.i18n.t(data.message_key || 'common.connection_successful');
                    const fullMsg = details.length > 0 ? `${baseMsg} (${details.join(', ')})` : baseMsg;
                    statusEl.innerHTML = `<div class="bg-success p-3 tag-text"><strong>${escapeHtml(fullMsg)}</strong></div>`;
                } else {
                    const errMsg = window.i18n.t(data.message_key || data.detail || 'common.connection_failed');
                    statusEl.innerHTML = `<div class="bg-danger p-3 tag-text"><strong>${escapeHtml(window.i18n.t('common.error'))}:</strong> ${escapeHtml(errMsg)}</div>`;
                }
            } catch (e) {
                statusEl.style.display = 'block';
                statusEl.innerHTML = `<div class="bg-danger p-3 tag-text"><strong>${escapeHtml(window.i18n.t('common.error'))}:</strong> ${escapeHtml(window.i18n.t('common.network_error'))}</div>`;
            } finally {
                btn.disabled = false;
                btn.textContent = origText;
            }
        },

        _toggleCustomNormRow(normMode) {
            const row = document.getElementById('wd-custom-norm-row');
            if (row) row.style.display = normMode === 'custom' ? 'grid' : 'none';
        },

        _setWDParamField(paramName, value, triggerSelectEvent = false) {
            if (paramName in WD_NUMERIC_PARAMS) {
                const el = document.getElementById(WD_NUMERIC_PARAMS[paramName].id);
                if (el && value !== undefined && value !== null) el.value = value;
                return;
            }
            if (paramName in WD_VEC3_PARAMS) {
                const spec = WD_VEC3_PARAMS[paramName];
                const vec = Array.isArray(value) && value.length === 3 ? value : spec.fallback;
                for (let i = 0; i < 3; i++) {
                    const el = document.getElementById(`${spec.prefix}${i}`);
                    if (el) el.value = vec[i];
                }
                return;
            }
            if (this.wdParamSelects?.[paramName] && value) {
                this.wdParamSelects[paramName].setValue(value, triggerSelectEvent);
            }
        },

        populateWDAdvancedParams(config, fixedBatchOne = false) {
            const cfg = { ...WD_FALLBACK_CONFIG, ...(config || {}) };

            const fixedHint = document.getElementById('wd-fixed-batch-hint');
            if (fixedHint) fixedHint.style.display = fixedBatchOne ? 'block' : 'none';

            for (const key of Object.keys(WD_NUMERIC_PARAMS)) this._setWDParamField(key, cfg[key]);
            for (const key of Object.keys(WD_VEC3_PARAMS)) this._setWDParamField(key, cfg[key]);
            for (const key of Object.keys(WD_SELECT_PARAMS)) this._setWDParamField(key, cfg[key], false);
            this._toggleCustomNormRow(cfg.normalization);
        },

        _getSelectedModelMeta() {
            const modelId = this.wdModelSelect ? this.wdModelSelect.getValue() : null;
            return modelId ? (this.wdModelsMap?.get(modelId) || null) : null;
        },

        resetSingleWDParam(paramName) {
            if (!paramName) return;
            const meta = this._getSelectedModelMeta();
            const defaults = { ...WD_FALLBACK_CONFIG, ...(meta?.default_config || {}) };
            this._setWDParamField(paramName, defaults[paramName], true);
        },

        resetAllWDParams() {
            const meta = this._getSelectedModelMeta();
            this.populateWDAdvancedParams(meta?.default_config || WD_FALLBACK_CONFIG, Boolean(meta?.fixed_batch_one));
        },

        collectClampedWDFormValues() {
            const modelName = this.wdModelSelect ? this.wdModelSelect.getValue() : null;
            const meta = this._getSelectedModelMeta();
            const baseCfg = {
                ...WD_FALLBACK_CONFIG,
                ...(meta?.default_config || {}),
                ...(meta?.effective_config || {})
            };

            const generalEl = document.getElementById('wd-general-threshold');
            const charEl = document.getElementById('wd-character-threshold');

            let blacklistedTags = [];
            const blacklistEl = document.getElementById('wd-blacklisted-tags');
            if (blacklistEl) {
                const text = this.app.tagInputHelper.getPlainTextFromDiv(blacklistEl);
                blacklistedTags = text.split(/\s+/).filter(t => t.length > 0);
            }

            const blacklistedCategories = [];
            document.querySelectorAll('.wd-category-btn').forEach(btn => {
                if (btn.classList.contains('bg-danger') && btn.dataset.category) {
                    blacklistedCategories.push(btn.dataset.category);
                }
            });

            const inferenceConfig = {};
            for (const [key, spec] of Object.entries(WD_NUMERIC_PARAMS)) {
                const el = document.getElementById(spec.id);
                inferenceConfig[key] = clampNumber(el ? el.value : '', { ...spec, fallback: baseCfg[key] });
            }
            for (const [key, spec] of Object.entries(WD_VEC3_PARAMS)) {
                const baseVec = Array.isArray(baseCfg[key]) && baseCfg[key].length === 3 ? baseCfg[key] : spec.fallback;
                inferenceConfig[key] = [0, 1, 2].map(i => {
                    const el = document.getElementById(`${spec.prefix}${i}`);
                    return clampNumber(el ? el.value : '', { ...spec, fallback: baseVec[i] });
                });
            }
            for (const key of Object.keys(WD_SELECT_PARAMS)) {
                inferenceConfig[key] = this.wdParamSelects?.[key] ? this.wdParamSelects[key].getValue() : baseCfg[key];
            }

            const multiFrameEnabledEl = document.getElementById('wd-multi-frame-enabled');
            const multiFrameMaxEl = document.getElementById('wd-multi-frame-max-frames');
            const multiFrameConsistencyEl = document.getElementById('wd-multi-frame-consistency');

            const external = this.collectExternalFormValues();
            const isExternal = external.enabled;
            const supportsModels = !isExternal || external.provider === 'blombooru_tagger';

            const payload = {
                general_threshold: clampNumber(generalEl ? generalEl.value : '', { min: 0.0, max: 1.0, fallback: 0.35 }),
                character_threshold: clampNumber(charEl ? charEl.value : '', { min: 0.0, max: 1.0, fallback: 0.85 }),
                blacklisted_tags: blacklistedTags,
                blacklisted_categories: blacklistedCategories,
                multi_frame_enabled: multiFrameEnabledEl ? multiFrameEnabledEl.checked : true,
                multi_frame_max_frames: Math.round(clampNumber(multiFrameMaxEl ? multiFrameMaxEl.value : '', { min: 1, max: 32, fallback: 12 })),
                multi_frame_consistency: Math.round(clampNumber(multiFrameConsistencyEl ? multiFrameConsistencyEl.value : '', { min: 1, max: 100, fallback: 30 })),
                external
            };

            if (supportsModels) {
                payload.inference_config = inferenceConfig;
                if (!isExternal) {
                    payload.model_name = modelName;
                } else {
                    payload.model_name = external.model_name || '';
                }
            } else {
                payload.model_name = external.provider;
            }

            return payload;
        },

        populateMultiFrameSettings(data) {
            const enabledEl = document.getElementById('wd-multi-frame-enabled');
            if (enabledEl && data.multi_frame_enabled != null) enabledEl.checked = Boolean(data.multi_frame_enabled);
            const maxEl = document.getElementById('wd-multi-frame-max-frames');
            if (maxEl && data.multi_frame_max_frames != null) maxEl.value = data.multi_frame_max_frames;
            const consistencyEl = document.getElementById('wd-multi-frame-consistency');
            if (consistencyEl && data.multi_frame_consistency != null) consistencyEl.value = data.multi_frame_consistency;
        },

        async loadAITaggerSettings() {
            try {
                const res = await fetch('/api/ai-tagger/settings');
                if (!res.ok) return;
                const data = await res.json();

                this.initWDAdvancedControls();

                const generalEl = document.getElementById('wd-general-threshold');
                if (generalEl && data.general_threshold != null) generalEl.value = data.general_threshold;

                const charEl = document.getElementById('wd-character-threshold');
                if (charEl && data.character_threshold != null) charEl.value = data.character_threshold;

                this.populateMultiFrameSettings(data);

                const blacklistEl = document.getElementById('wd-blacklisted-tags');
                if (blacklistEl && data.blacklisted_tags) {
                    blacklistEl.textContent = data.blacklisted_tags.join(' ');
                    setTimeout(() => this.app.tagInputHelper.validateAndStyleTags(blacklistEl), 100);
                }

                const blacklistedCategories = new Set(data.blacklisted_categories || []);
                document.querySelectorAll('.wd-category-btn').forEach(btn => {
                    const cat = btn.dataset.category;
                    this.setCategoryButtonState(btn, blacklistedCategories.has(cat));
                    if (!btn.dataset.bound) {
                        btn.dataset.bound = 'true';
                        btn.addEventListener('click', () => {
                            this.setCategoryButtonState(btn, !btn.classList.contains('bg-danger'));
                        });
                    }
                });

                this.wdLocalModelsMap.clear();
                const modelsList = Array.isArray(data.models) ? data.models : [];
                modelsList.forEach(m => this.wdLocalModelsMap.set(m.id, m));
                this.wdLocalModelName = data.model_name || (modelsList[0]?.id || '');

                const actionBtn = document.getElementById('wd-model-action-btn');
                if (actionBtn && !this.wdModelActionBtnBound) {
                    this.wdModelActionBtnBound = true;
                    actionBtn.addEventListener('click', () => this.handleWDModelAction());
                }

                this.populateExternalSettings(data);
                await this.updateExternalModeUI();
                window.unsavedChanges?.markFormClean('admin-ai-tagger');
            } catch (e) {
                console.error('Error loading AI Tagger settings:', e);
            }
        },

        async onWDModelSelectionChange(modelId) {
            const meta = modelId ? this.wdModelsMap.get(modelId) : null;
            if (meta) {
                this.populateWDAdvancedParams(meta.effective_config || meta.default_config, Boolean(meta.fixed_batch_one));
            }
            await this.updateWDModelActionBtn(modelId);
        },

        setCategoryButtonState(btn, isBlacklisted) {
            if (isBlacklisted) {
                btn.classList.remove('bg', 'hover:border-primary');
                btn.classList.add('bg-danger', 'border-danger', 'tag-text', 'hover:bg-danger');
            } else {
                btn.classList.remove('bg-danger', 'border-danger', 'tag-text', 'hover:bg-danger');
                btn.classList.add('bg', 'hover:border-primary');
            }
        },

        async updateWDModelActionBtn(modelName) {
            const btn = document.getElementById('wd-model-action-btn');
            if (!btn) return;

            if (!modelName) {
                btn.style.display = 'none';
                this.wdModelActionState = null;
                return;
            }

            if (this._isExternalEnabled()) {
                const urlEl = document.getElementById('wd-external-url');
                const currentUrl = urlEl ? urlEl.value.trim() : '';
                if (!this.wdSavedExternalEnabled || this.wdSavedExternalUrl !== currentUrl) {
                    btn.style.display = 'none';
                    this.wdModelActionState = null;
                    return;
                }
            }

            try {
                const res = await fetch(`/api/ai-tagger/model-status/${encodeURIComponent(modelName)}`);
                if (!res.ok) {
                    btn.style.display = 'none';
                    this.wdModelActionState = null;
                    return;
                }
                const status = await res.json();
                const isCustom = Boolean(status.is_custom);
                const isDownloaded = isCustom || Boolean(status.is_downloaded);
                const displayName = status.display_name || modelName;
                this.wdModelActionState = { modelName, displayName, isDownloaded, isCustom };

                if (this.wdModelsMap.has(modelName)) {
                    const existing = this.wdModelsMap.get(modelName);
                    existing.is_downloaded = isDownloaded;
                    if (status.default_config) existing.default_config = status.default_config;
                    if (status.effective_config) existing.effective_config = status.effective_config;
                    existing.fixed_batch_one = Boolean(status.fixed_batch_one);
                }

                btn.style.display = 'flex';
                if (isDownloaded) {
                    const label = window.i18n.t('common.delete');
                    btn.className = 'btn-danger p-2 flex items-center justify-center flex-shrink-0 text-xs cursor-pointer';
                    btn.title = label;
                    btn.setAttribute('aria-label', label);
                    btn.innerHTML = window.Icons.trash({ size: 14, extra: 'aria-hidden="true"' });
                } else {
                    const label = window.i18n.t('common.download');
                    btn.className = 'btn-primary p-2 flex items-center justify-center flex-shrink-0 text-xs cursor-pointer';
                    btn.title = label;
                    btn.setAttribute('aria-label', label);
                    btn.innerHTML = window.Icons.download({ size: 14, extra: 'aria-hidden="true"' });
                }
            } catch (e) {
                console.error('Error checking model status:', e);
                btn.style.display = 'none';
                this.wdModelActionState = null;
            }
        },

        async handleWDModelAction() {
            if (!this.wdModelActionState?.modelName) return;
            const { modelName, displayName, isDownloaded, isCustom } = this.wdModelActionState;

            if (isDownloaded) {
                const modal = new ModalHelper({
                    id: 'delete-model-modal',
                    type: 'danger',
                    title: window.i18n.t('modal.delete_model.title'),
                    message: window.i18n.t('modal.delete_model.message', { modelName: displayName }),
                    confirmText: window.i18n.t('common.delete'),
                    cancelText: window.i18n.t('common.cancel'),
                    confirmId: 'delete-model-confirm-yes',
                    cancelId: 'delete-model-confirm-no',
                    onConfirm: async () => {
                        const btn = document.getElementById('wd-model-action-btn');
                        if (btn) btn.disabled = true;
                        try {
                            const respData = await app.apiCall(`/api/ai-tagger/model/${encodeURIComponent(modelName)}`, {
                                method: 'DELETE'
                            });
                            app.showNotification(window.i18n.t('notifications.admin.model_deleted'), 'success');

                            if (isCustom) {
                                const wasDirty = window.unsavedChanges?.isFormDirty('admin-ai-tagger');
                                this.wdModelsMap.delete(modelName);
                                if (this.wdModelSelect) {
                                    this.wdModelSelect.removeOption(modelName);
                                    if (respData.active_model && this.wdModelsMap.has(respData.active_model)) {
                                        this.wdModelSelect.setValue(respData.active_model, false);
                                    }
                                    await this.onWDModelSelectionChange(this.wdModelSelect.getValue());
                                }
                                if (!wasDirty) window.unsavedChanges?.markFormClean('admin-ai-tagger');
                            } else {
                                await this.updateWDModelActionBtn(modelName);
                            }
                        } catch (e) {
                            app.showNotification(e.message, 'error');
                        } finally {
                            if (btn) btn.disabled = false;
                        }
                    }
                });
                modal.show();
            } else {
                const downloadModal = new ModelDownloadModal();
                const isReady = await downloadModal.ensureModelReady(modelName);
                if (isReady) {
                    await this.updateWDModelActionBtn(modelName);
                }
            }
        },

        initCustomModelUploader() {
            this.wdStagedModelFiles = [];
            window.setUnsavedChanges?.('admin-custom-onnx-model', () => Boolean(
                (this.wdStagedModelFiles && this.wdStagedModelFiles.length > 0) ||
                document.getElementById('wd-custom-model-name')?.value.trim()
            ));
            const area = document.getElementById('wd-custom-model-upload-area');
            const input = document.getElementById('wd-custom-model-files');
            const uploadBtn = document.getElementById('wd-upload-custom-model-btn');

            if (area && input) {
                area.addEventListener('click', (e) => {
                    if (e.target !== input) input.click();
                });
                area.addEventListener('keydown', (e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        input.click();
                    }
                });
                area.addEventListener('dragover', (e) => {
                    e.preventDefault();
                    area.classList.add('drag-over');
                });
                area.addEventListener('dragleave', () => area.classList.remove('drag-over'));
                area.addEventListener('drop', (e) => {
                    e.preventDefault();
                    area.classList.remove('drag-over');
                    if (e.dataTransfer?.files?.length) {
                        this.addCustomModelFiles(e.dataTransfer.files);
                    }
                });
                input.addEventListener('change', () => {
                    if (input.files?.length) {
                        this.addCustomModelFiles(input.files);
                        input.value = '';
                    }
                });
            }

            if (uploadBtn) {
                uploadBtn.addEventListener('click', () => this.uploadCustomModel());
            }
        },

        addCustomModelFiles(fileList) {
            const nameInput = document.getElementById('wd-custom-model-name');

            for (const file of Array.from(fileList)) {
                const role = classifyUploadRole(file.name);
                if (role === 'other') {
                    app.showNotification(
                        window.i18n.t('admin.ai_tagger.unsupported_file_type', { filename: file.name }),
                        'error'
                    );
                    continue;
                }
                const lower = file.name.toLowerCase();
                this.wdStagedModelFiles = this.wdStagedModelFiles.filter(
                    existing => existing.name.toLowerCase() !== lower
                );
                this.wdStagedModelFiles.push(file);

                if (role === 'model' && nameInput && !nameInput.value.trim()) {
                    const stem = file.name.replace(/\.onnx$/i, '').trim();
                    if (stem && stem.toLowerCase() !== 'model') {
                        nameInput.value = stem;
                    }
                }
            }
            this.renderStagedCustomModelFiles();
        },

        renderStagedCustomModelFiles() {
            const listEl = document.getElementById('wd-custom-model-file-list');
            if (!listEl) return;
            listEl.innerHTML = '';

            const roleLabels = {
                model: window.i18n.t('common.model'),
                labels: window.i18n.t('admin.ai_tagger.file_role_labels'),
                config: window.i18n.t('admin.ai_tagger.file_role_config'),
                weights: window.i18n.t('admin.ai_tagger.file_role_weights')
            };

            this.wdStagedModelFiles.forEach((file, idx) => {
                const role = classifyUploadRole(file.name);
                const li = document.createElement('li');
                li.className = 'flex items-center justify-between gap-2 px-3 py-1.5 surface border';

                const left = document.createElement('div');
                left.className = 'flex items-center gap-2 min-w-0';

                const badge = document.createElement('span');
                badge.className = 'px-1.5 py-0.5 border border-primary text-[10px] uppercase font-bold shrink-0';
                badge.textContent = roleLabels[role] || role;

                const fname = document.createElement('span');
                fname.className = 'font-mono truncate';
                fname.textContent = file.name;

                const size = document.createElement('span');
                size.className = 'text-secondary shrink-0';
                size.textContent = `(${formatFileSize(file.size)})`;

                left.appendChild(badge);
                left.appendChild(fname);
                left.appendChild(size);

                const removeBtn = document.createElement('button');
                removeBtn.type = 'button';
                removeBtn.className = 'btn p-1 text-secondary hover:text-danger shrink-0 cursor-pointer';
                removeBtn.setAttribute('aria-label', `${window.i18n.t('common.remove')}: ${file.name}`);
                removeBtn.innerHTML = window.Icons.close({ size: 12, extra: 'aria-hidden="true"' });
                removeBtn.addEventListener('click', () => {
                    this.wdStagedModelFiles.splice(idx, 1);
                    this.renderStagedCustomModelFiles();
                });

                li.appendChild(left);
                li.appendChild(removeBtn);
                listEl.appendChild(li);
            });
        },

        uploadCustomModel() {
            const files = this.wdStagedModelFiles || [];
            const modelCount = files.filter(f => classifyUploadRole(f.name) === 'model').length;
            const labelCount = files.filter(f => classifyUploadRole(f.name) === 'labels').length;

            if (modelCount !== 1 || labelCount < 1) {
                app.showNotification(window.i18n.t('admin.ai_tagger.select_onnx_and_labels_error'), 'error');
                return;
            }

            const uploadBtn = document.getElementById('wd-upload-custom-model-btn');
            const statusBox = document.getElementById('wd-custom-model-upload-status');
            const progressTrack = document.getElementById('wd-custom-model-progress-track');
            const progressBar = document.getElementById('wd-custom-model-progress');
            const statusText = document.getElementById('wd-custom-model-status-text');
            const nameInput = document.getElementById('wd-custom-model-name');

            const setProgress = (pct, validating = false) => {
                if (progressBar) {
                    progressBar.style.width = `${pct}%`;
                    progressBar.classList.toggle('animate-pulse', validating);
                }
                if (progressTrack) {
                    progressTrack.setAttribute('aria-valuenow', String(pct));
                }
            };

            const formData = new FormData();
            files.forEach(f => formData.append('files', f, f.name));
            formData.append('name', nameInput ? nameInput.value.trim() : '');

            if (uploadBtn) uploadBtn.disabled = true;
            if (statusBox) statusBox.style.display = 'block';
            setProgress(0, false);
            if (statusText) statusText.textContent = window.i18n.t('admin.ai_tagger.uploading_progress', { percent: 0 });

            const xhr = new XMLHttpRequest();
            xhr.open('POST', '/api/ai-tagger/custom-models');

            xhr.upload.addEventListener('progress', (e) => {
                if (!e.lengthComputable) return;
                const pct = Math.min(100, Math.round((e.loaded / e.total) * 100));
                if (pct >= 100) {
                    setProgress(100, true);
                    if (statusText) statusText.textContent = window.i18n.t('admin.ai_tagger.validating_model');
                } else {
                    setProgress(pct, false);
                    if (statusText) {
                        statusText.textContent = window.i18n.t('admin.ai_tagger.uploading_progress', { percent: pct });
                    }
                }
            });

            xhr.upload.addEventListener('load', () => {
                setProgress(100, true);
                if (statusText) statusText.textContent = window.i18n.t('admin.ai_tagger.validating_model');
            });

            xhr.addEventListener('load', async () => {
                if (uploadBtn) uploadBtn.disabled = false;
                if (statusBox) statusBox.style.display = 'none';

                let body = {};
                try {
                    body = JSON.parse(xhr.responseText || '{}');
                } catch (_) {
                    body = {};
                }

                if (xhr.status >= 200 && xhr.status < 300 && body.model) {
                    this.wdStagedModelFiles = [];
                    this.renderStagedCustomModelFiles();
                    if (nameInput) nameInput.value = '';

                    const newModel = body.model;
                    this.wdModelsMap.set(newModel.id, newModel);

                    if (this.wdModelSelect) {
                        this.wdModelSelect.addOption(newModel.id, newModel.display_name, true, 'wrench');
                        await this.onWDModelSelectionChange(newModel.id);
                    }

                    app.showNotification(
                        window.i18n.t('admin.ai_tagger.custom_model_uploaded', { name: newModel.display_name }),
                        'success'
                    );
                    if (Array.isArray(body.warnings) && body.warnings.length > 0) {
                        app.showNotification(body.warnings.join(' '), 'warning');
                    }
                } else {
                    const detail = typeof body.detail === 'string' ? window.i18n.t(body.detail) : null;
                    app.showNotification(detail || window.i18n.t('notifications.upload_failed'), 'error');
                }
            });

            xhr.addEventListener('error', () => {
                if (uploadBtn) uploadBtn.disabled = false;
                if (statusBox) statusBox.style.display = 'none';
                app.showNotification(window.i18n.t('common.network_error'), 'error');
            });

            xhr.send(formData);
        },

        async testAITaggerModel() {
            const testBtn = document.getElementById('test-ai-tagger-btn');
            if (!testBtn) return;

            const payload = this.collectClampedWDFormValues();
            const ext = payload.external || {};

            if (ext.enabled) {
                if (!ext.url) {
                    this.renderWDTestResult(null, window.i18n.t('admin.ai_tagger.error_external_invalid_url'));
                    return;
                }
                if (ext.provider === 'blombooru_tagger' && !payload.model_name) {
                    this.renderWDTestResult(null, window.i18n.t('admin.ai_tagger.error_external_model_required'));
                    return;
                }
                if (
                    ext.provider === 'blombooru_tagger' &&
                    this.wdSavedExternalEnabled &&
                    this.wdSavedExternalUrl === ext.url
                ) {
                    const meta = this.wdModelsMap.get(payload.model_name);
                    if (meta && !meta.is_custom && !meta.is_downloaded) {
                        const downloadModal = new ModelDownloadModal();
                        const isReady = await downloadModal.ensureModelReady(payload.model_name);
                        if (!isReady) return;
                        await this.updateWDModelActionBtn(payload.model_name);
                    }
                }
            } else {
                if (!payload.model_name) return;
                const meta = this.wdModelsMap.get(payload.model_name);
                if (!meta?.is_custom) {
                    const downloadModal = new ModelDownloadModal();
                    const isReady = await downloadModal.ensureModelReady(payload.model_name);
                    if (!isReady) return;
                    await this.updateWDModelActionBtn(payload.model_name);
                }
            }

            const origText = testBtn.textContent;
            testBtn.disabled = true;
            testBtn.textContent = window.i18n.t('admin.actions.testing');

            try {
                const res = await fetch('/api/ai-tagger/test', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    const detail = typeof data.detail === 'string' ? window.i18n.t(data.detail) : null;
                    throw new Error(detail || window.i18n.t('notifications.error_occurred'));
                }
                this.renderWDTestResult(data, null);
            } catch (e) {
                this.renderWDTestResult(null, e.message);
            } finally {
                testBtn.disabled = false;
                testBtn.textContent = origText;
            }
        },

        renderWDTestResult(data, errorMessage) {
            const panel = document.getElementById('wd-model-test-result');
            if (!panel) return;

            panel.innerHTML = '';
            panel.style.display = 'block';

            const header = document.createElement('div');
            header.className = 'flex items-center justify-between gap-2 pb-2 border-b';

            const titleWrap = document.createElement('div');
            titleWrap.className = 'font-bold text-xs flex items-center gap-2';
            titleWrap.textContent = window.i18n.t('admin.ai_tagger.test_result_title');

            const closeBtn = document.createElement('button');
            closeBtn.type = 'button';
            closeBtn.className = 'btn p-1 text-secondary hover:text cursor-pointer';
            closeBtn.setAttribute('aria-label', window.i18n.t('common.close'));
            closeBtn.innerHTML = window.Icons.close({ size: 12, extra: 'aria-hidden="true"' });
            closeBtn.addEventListener('click', () => {
                panel.style.display = 'none';
                panel.innerHTML = '';
            });

            header.appendChild(titleWrap);
            header.appendChild(closeBtn);
            panel.appendChild(header);

            if (errorMessage) {
                panel.classList.add('border-danger');
                const errEl = document.createElement('div');
                errEl.className = 'text-danger font-mono break-words';
                errEl.textContent = errorMessage;
                panel.appendChild(errEl);
                return;
            }

            panel.classList.remove('border-danger');

            const eff = data.effective_settings || {};
            const inf = eff.inference_config || {};

            const bodyLayout = document.createElement('div');
            bodyLayout.className = 'flex flex-col sm:flex-row gap-4 items-start';

            const thumb = document.createElement('img');
            thumb.src = '/static/images/no-thumbnail.png';
            thumb.alt = 'no-thumbnail.png';
            thumb.width = 112;
            thumb.height = 112;
            thumb.className = 'w-28 h-28 shrink-0 border surface object-contain';
            bodyLayout.appendChild(thumb);

            const detailsCol = document.createElement('div');
            detailsCol.className = 'flex-1 min-w-0 space-y-3';

            const metaGrid = document.createElement('div');
            metaGrid.className = 'flex flex-wrap gap-2 text-[11px] font-mono text-secondary';
            const isThirdPartyExternal = Boolean(data.is_external) && data.external_provider !== 'blombooru_tagger';
            const metaPills = isThirdPartyExternal
                ? [
                    `provider=${data.external_provider || data.provider}`,
                    `time=${data.inference_time_ms}ms`,
                    ...(data.detected_format ? [`format=${data.detected_format}`] : []),
                    `general_threshold=${eff.general_threshold}`,
                    `character_threshold=${eff.character_threshold}`
                ]
                : [
                    `model=${data.display_name || data.model_used}`,
                    `time=${data.inference_time_ms}ms`,
                    `provider=${data.provider || 'CPUExecutionProvider'}`,
                    `general_threshold=${eff.general_threshold}`,
                    `character_threshold=${eff.character_threshold}`,
                    `batch_size=${inf.batch_size}`,
                    `temperature=${inf.temperature}`,
                    `input_size=${inf.input_size}`,
                    `input_layout=${inf.input_layout}`,
                    `output_activation=${data.resolved_activation || inf.output_activation}`
                ];
            metaPills.forEach(item => {
                const pill = document.createElement('span');
                pill.className = 'px-2 py-0.5 surface border';
                pill.textContent = item;
                metaGrid.appendChild(pill);
            });
            detailsCol.appendChild(metaGrid);

            if (Array.isArray(data.warnings) && data.warnings.length > 0) {
                const warnList = document.createElement('ul');
                warnList.className = 'space-y-1 text-warning';
                data.warnings.forEach(w => {
                    const li = document.createElement('li');
                    li.textContent = w;
                    warnList.appendChild(li);
                });
                detailsCol.appendChild(warnList);
            }

            const validTagCats = new Set(['general', 'character', 'copyright', 'artist', 'meta']);
            const makeTagBadge = (t, extraClass = '') => {
                const span = document.createElement('span');
                const rawCat = (t.category || 'general').toLowerCase();
                const cat = validTagCats.has(rawCat) ? rawCat : 'general';
                span.className = `tag ${cat} tag-text${extraClass ? ' ' + extraClass : ''}`;
                span.textContent = `${t.name} (${(Number(t.confidence || 0) * 100).toFixed(1)}%)`;
                return span;
            };

            const tags = Array.isArray(data.tags) ? data.tags : [];
            if (tags.length > 0) {
                const tagsWrap = document.createElement('div');
                tagsWrap.className = 'flex flex-wrap gap-1.5 pt-1';
                tags.forEach(t => tagsWrap.appendChild(makeTagBadge(t)));
                detailsCol.appendChild(tagsWrap);
            } else {
                const emptyMsg = document.createElement('div');
                emptyMsg.className = 'text-secondary italic';
                emptyMsg.textContent = window.i18n.t('admin.ai_tagger.test_no_tags');
                detailsCol.appendChild(emptyMsg);

                if (Array.isArray(data.top_raw_tags) && data.top_raw_tags.length > 0) {
                    const rawContainer = document.createElement('div');
                    rawContainer.className = 'pt-2 border-t space-y-1.5';

                    const rawTitle = document.createElement('div');
                    rawTitle.className = 'text-[11px] font-bold text-secondary';
                    rawTitle.textContent = window.i18n.t('admin.ai_tagger.test_top_raw_tags');
                    rawContainer.appendChild(rawTitle);

                    const rawWrap = document.createElement('div');
                    rawWrap.className = 'flex flex-wrap gap-1.5';
                    data.top_raw_tags.slice(0, 8).forEach(t => rawWrap.appendChild(makeTagBadge(t, 'opacity-75')));
                    rawContainer.appendChild(rawWrap);
                    detailsCol.appendChild(rawContainer);
                }
            }

            bodyLayout.appendChild(detailsCol);
            panel.appendChild(bodyLayout);
        },

        async saveAITaggerSettings() {
            const btn = document.getElementById('save-ai-tagger-btn');
            const originalText = btn.textContent;
            btn.disabled = true;
            btn.textContent = window.i18n.t('modal.buttons.saving');

            const payload = this.collectClampedWDFormValues();

            try {
                const res = await fetch('/api/ai-tagger/settings', {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });

                if (!res.ok) {
                    const err = await res.json().catch(() => ({}));
                    const detail = typeof err.detail === 'string' ? window.i18n.t(err.detail) : null;
                    throw new Error(detail || window.i18n.t('notifications.admin.error_saving_settings'));
                }

                const savedData = await res.json();
                if (Array.isArray(savedData.models)) {
                    this.wdLocalModelsMap.clear();
                    savedData.models.forEach(m => this.wdLocalModelsMap.set(m.id, m));
                }
                if (savedData.model_name) {
                    this.wdLocalModelName = savedData.model_name;
                }
                this.populateExternalSettings(savedData);
                await this.updateExternalModeUI();

                const generalEl = document.getElementById('wd-general-threshold');
                if (generalEl && savedData.general_threshold != null) generalEl.value = savedData.general_threshold;
                const charEl = document.getElementById('wd-character-threshold');
                if (charEl && savedData.character_threshold != null) charEl.value = savedData.character_threshold;
                this.populateMultiFrameSettings(savedData);

                window.unsavedChanges?.markFormClean('admin-ai-tagger');
                app.showNotification(window.i18n.t('admin.ai_tagger.settings_saved'), 'success');
            } catch (e) {
                app.showNotification(e.message, 'error');
            } finally {
                btn.disabled = false;
                btn.textContent = originalText;
            }
        },

        _initAITaggerJobsListeners() {
            if (this.aiTaggerJobsListenersBound) return;
            this.aiTaggerJobsListenersBound = true;
            window.addEventListener('aiTaggerJobsUpdated', () => this.loadAITaggerJobs());
            document.addEventListener('visibilitychange', () => {
                if (!document.hidden && this.aiTaggerJobsPollTimer) {
                    this.loadAITaggerJobs();
                }
            });
        },

        _updateAITaggerJobsPolling(activeCount) {
            if (this.aiTaggerJobsPollTimer) {
                clearInterval(this.aiTaggerJobsPollTimer);
                this.aiTaggerJobsPollTimer = null;
            }
            if (activeCount > 0) {
                this.aiTaggerJobsPollTimer = setInterval(() => {
                    if (!document.hidden) {
                        this.loadAITaggerJobs();
                    }
                }, 2000);
            }
        },

        async loadAITaggerJobs() {
            const listEl = document.getElementById('ai-tagger-jobs-list');
            if (!listEl) return;

            this._initAITaggerJobsListeners();

            try {
                const res = await fetch('/api/ai-tagger/jobs');
                if (!res.ok) return;
                const data = await res.json();
                const jobs = Array.isArray(data.jobs) ? data.jobs : [];
                const activeCount = data.active_count || 0;

                const hadActive = Boolean(this._aiTaggerJobsHadActive);
                this._aiTaggerJobsHadActive = activeCount > 0;
                if (hadActive && activeCount === 0 && window.aiTaggerBanner) {
                    window.aiTaggerBanner.refresh();
                }

                this.renderAITaggerJobs(jobs);
                this._updateAITaggerJobsPolling(activeCount);
            } catch (e) {
                console.error('Error loading AI tagger background jobs:', e);
            }
        },

        renderAITaggerJobs(jobs) {
            const listEl = document.getElementById('ai-tagger-jobs-list');
            if (!listEl) return;

            listEl.innerHTML = '';

            if (!jobs || jobs.length === 0) {
                const empty = document.createElement('li');
                empty.className = 'bg p-4 border text-xs text-secondary';
                empty.textContent = window.i18n.t('admin.ai_tagger.no_background_jobs');
                listEl.appendChild(empty);
                return;
            }

            const statusBadgeStyles = {
                queued: 'surface text-secondary border',
                running: 'bg-primary primary-text',
                completed: 'bg-success tag-text',
                cancelled: 'surface text-secondary border',
                interrupted: 'bg-warning tag-text',
                failed: 'bg-danger tag-text'
            };

            const barStyles = {
                completed: 'bg-success',
                failed: 'bg-danger',
                interrupted: 'bg-warning',
                cancelled: 'bg-secondary',
                queued: 'bg-primary',
                running: 'bg-primary'
            };

            jobs.forEach(job => {
                const status = job.status || 'queued';
                const snap = job.settings_snapshot || {};
                const modelLabel = snap.model_display_name || snap.model_name || '';
                const total = job.total || 0;
                const processed = job.processed || 0;
                const tagged = job.tagged || 0;
                const skipped = job.skipped || 0;
                const failed = job.failed || 0;
                const pct = total > 0 ? Math.min(100, Math.round((processed / total) * 100)) : 0;
                const isActive = status === 'queued' || status === 'running';
                const canReview = !isActive && (job.has_predictions || tagged > 0);
                const canResume = (status === 'interrupted' || status === 'cancelled' || status === 'failed') && processed < total;

                const li = document.createElement('li');
                li.className = 'bg p-3 sm:p-4 border space-y-2.5';

                // Header row
                const header = document.createElement('div');
                header.className = 'flex flex-wrap items-center justify-between gap-2';

                const left = document.createElement('div');
                left.className = 'flex flex-wrap items-center gap-2 min-w-0';

                const badge = document.createElement('span');
                badge.className = `px-2 py-0.5 text-[11px] font-bold uppercase shrink-0 ${statusBadgeStyles[status] || 'surface text-secondary border'}`;
                badge.textContent = window.i18n.t(`common.${status}`);

                const modelSpan = document.createElement('span');
                modelSpan.className = 'font-bold text-xs break-words min-w-0';
                modelSpan.textContent = modelLabel;

                left.appendChild(badge);
                left.appendChild(modelSpan);

                const timeSpan = document.createElement('span');
                timeSpan.className = 'text-[11px] text-secondary shrink-0';
                timeSpan.textContent = formatDateTime(job.finished_at || job.created_at);

                header.appendChild(left);
                header.appendChild(timeSpan);
                li.appendChild(header);

                // Progress bar
                const track = document.createElement('div');
                track.className = 'w-full surface h-2.5 overflow-hidden border';
                track.setAttribute('role', 'progressbar');
                track.setAttribute('aria-valuemin', '0');
                track.setAttribute('aria-valuemax', '100');
                track.setAttribute('aria-valuenow', String(pct));
                track.setAttribute('aria-label', `${modelLabel}: ${pct}%`);

                const bar = document.createElement('div');
                bar.className = `h-full ${barStyles[status] || 'bg-primary'} transition-all duration-150`;
                bar.style.width = `${pct}%`;
                track.appendChild(bar);
                li.appendChild(track);

                // Stats row
                const stats = document.createElement('div');
                stats.className = 'flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-secondary';

                const processedEl = document.createElement('span');
                processedEl.textContent = window.i18n.t('bulk_modal.progress.items_processed', {
                    scannedMedia: processed,
                    totalMedia: total
                });
                stats.appendChild(processedEl);

                const taggedEl = document.createElement('span');
                taggedEl.className = 'text-primary';
                taggedEl.textContent = window.i18n.t('bulk_modal.progress.tagged', { count: tagged });
                stats.appendChild(taggedEl);

                const skippedEl = document.createElement('span');
                skippedEl.textContent = window.i18n.t('bulk_modal.progress.skipped', { count: skipped });
                stats.appendChild(skippedEl);

                if (failed > 0) {
                    const failedEl = document.createElement('span');
                    failedEl.className = 'text-danger';
                    failedEl.textContent = window.i18n.t('upload.progress.failed', { count: failed });
                    stats.appendChild(failedEl);
                }

                if (status === 'running' && (job.frames_total || 0) > 1) {
                    const frameEl = document.createElement('span');
                    frameEl.textContent = window.i18n.t('common.frames_progress', {
                        done: job.frames_done || 0,
                        total: job.frames_total || 0
                    });
                    stats.appendChild(frameEl);
                }
                li.appendChild(stats);

                if (job.error) {
                    const errEl = document.createElement('p');
                    errEl.className = 'text-xs text-danger break-words';
                    errEl.textContent = window.i18n.t(job.error);
                    li.appendChild(errEl);
                }

                // Actions row
                const actions = document.createElement('div');
                actions.className = 'flex flex-wrap gap-2 pt-1';

                const makeBtn = (label, cls, onClick) => {
                    const b = document.createElement('button');
                    b.type = 'button';
                    b.className = `${cls} flex-1 sm:flex-none min-h-[36px] sm:min-h-0 px-3 py-1.5 text-xs font-medium cursor-pointer`;
                    b.textContent = label;
                    if (modelLabel) {
                        b.setAttribute('aria-label', `${label} (${modelLabel})`);
                    }
                    b.addEventListener('click', onClick);
                    return b;
                };

                if (isActive) {
                    actions.appendChild(makeBtn(window.i18n.t('common.cancel'), 'btn-danger', () => this.cancelAITaggerJob(job.id)));
                } else {
                    if (canResume) {
                        actions.appendChild(makeBtn(window.i18n.t('common.resume'), 'btn-primary', () => this.resumeAITaggerJob(job.id)));
                    }
                    if (canReview) {
                        const reviewCls = status === 'completed' ? 'btn-primary' : 'btn';
                        actions.appendChild(makeBtn(window.i18n.t('common.review'), reviewCls, () => this.reviewAITaggerJob(job.id)));
                    }
                    actions.appendChild(makeBtn(window.i18n.t('common.delete'), 'btn-danger', () => this.deleteAITaggerJob(job.id)));
                }

                li.appendChild(actions);
                listEl.appendChild(li);
            });
        },

        async cancelAITaggerJob(jobId) {
            try {
                await app.apiCall(`/api/ai-tagger/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' });
                app.showNotification(window.i18n.t('admin.ai_tagger.job_cancelled'), 'info');
                window.dispatchEvent(new CustomEvent('aiTaggerJobsUpdated'));
            } catch (e) {
                app.showNotification(e.message, 'error');
            }
        },

        async resumeAITaggerJob(jobId) {
            try {
                await app.apiCall(`/api/ai-tagger/jobs/${encodeURIComponent(jobId)}/resume`, { method: 'POST' });
                app.showNotification(window.i18n.t('admin.ai_tagger.job_resumed'), 'success');
                window.dispatchEvent(new CustomEvent('aiTaggerJobsUpdated'));
            } catch (e) {
                app.showNotification(e.message, 'error');
            }
        },

        async reviewAITaggerJob(jobId) {
            if (!this.aiTaggerReviewModal) {
                this.aiTaggerReviewModal = new BulkWDTaggerModal({
                    onSave: () => {
                        this.loadTagStats();
                        this.loadAITaggerJobs();
                    }
                });
            }
            await this.aiTaggerReviewModal.reviewJob(jobId);
        },

        async deleteAITaggerJob(jobId) {
            try {
                await app.apiCall(`/api/ai-tagger/jobs/${encodeURIComponent(jobId)}`, { method: 'DELETE' });
                app.showNotification(window.i18n.t('admin.ai_tagger.job_deleted'), 'success');
                window.dispatchEvent(new CustomEvent('aiTaggerJobsUpdated'));
            } catch (e) {
                app.showNotification(e.message, 'error');
            }
        }
    });
})();
