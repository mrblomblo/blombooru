class MediaViewerBase {
    constructor() {
        this.currentMedia = null;
        this.fullscreenViewer = null;
    }

    el(id) {
        return document.getElementById(id);
    }

    initFullscreenViewer() {
        this.fullscreenViewer = new FullscreenMediaViewer();
    }

    // Common rendering methods
    setupAIMetadataToggle() {
        const toggle = this.el('ai-metadata-toggle');

        if (toggle) {
            const newToggle = toggle.cloneNode(true);
            toggle.parentNode.replaceChild(newToggle, toggle);

            newToggle.addEventListener('click', (e) => {
                const content = this.el('ai-metadata-content');
                const chevron = this.el('ai-metadata-chevron');

                if (content) {
                    const isHidden = content.style.display === 'none';
                    content.style.display = isHidden ? 'block' : 'none';

                    if (chevron) {
                        chevron.style.transform = isHidden ? 'rotate(180deg)' : 'rotate(0deg)';
                    }
                }
            });
        }
    }

    buildRatingSelectHtml(rating) {
        const current = rating || 'safe';
        const ratings = ['safe', 'questionable', 'explicit'];
        const selectArrow = window.Icons.selectArrow({ size: 10 });

        const options = ratings.map(r => {
            const label = window.i18n.t(`common.${r}`);
            const selected = r === current ? ' selected' : '';
            return `<div class="custom-select-option px-2.5 py-1.5 cursor-pointer hover:surface text text-xs${selected}" data-value="${r}">${label}</div>`;
        }).join('');

        return `
            <div id="rating-select-inline" class="custom-select ml-auto" data-value="${current}" style="min-width:7rem;max-width:9rem">
                <button class="custom-select-trigger w-full flex items-center justify-between gap-1 px-2 py-0.5 bg border text-xs cursor-pointer hover:border-primary transition-colors focus:outline-none focus:border-primary" type="button">
                    <span class="custom-select-value text truncate">${window.i18n.t(`common.${current}`)}</span>
                    ${selectArrow}
                </button>
                <div class="custom-select-dropdown bg border border-primary max-h-48 overflow-y-auto shadow-lg z-20">
                    ${options}
                </div>
            </div>`;
    }

    renderInfo(media, options = {}) {
        const { downloadUrl, isShared } = options;
        const isAdmin = !isShared && Boolean(options.isAdmin || (typeof app !== 'undefined' && app.isAdminMode));

        const getChevronHtml = (id) => {
            if (typeof window !== 'undefined' && window.Icons?.chevronDown) {
                return window.Icons.chevronDown({ size: 12, id, class: 'transition-transform duration-200 shrink-0' });
            }
            return `<svg width="12" height="12" viewBox="0 0 24 24" id="${id}" class="transition-transform duration-200 shrink-0"><use href="#icon-chevron-down"></use></svg>`;
        };

        const dateFormatted = new Date(media.custom_date || media.uploaded_at).toLocaleDateString();

        let dateRowHtml = '';
        if (isAdmin) {
            dateRowHtml = `
                <div class="info-row flex-col">
                    <div id="edit-date-toggle" class="flex justify-between items-center w-full cursor-pointer hover:text-primary transition-colors group select-none">
                        <span class="flex items-center gap-1.5 flex-shrink-0">
                            ${window.i18n.t('media.info.custom_date')}
                            ${getChevronHtml('edit-date-chevron')}
                        </span>
                        <strong class="text-right">${dateFormatted}</strong>
                    </div>
                    <div id="edit-date-content" style="display: none;" class="w-full mt-2">
                        <input type="datetime-local" id="custom-date-input"
                            class="w-full bg px-2 py-1 border text-xs focus:outline-none hover:border-primary transition-colors focus:border-primary">
                        <button id="save-custom-date-btn" class="btn-primary w-full px-3 py-1 mt-2 cursor-pointer" style="display: none;">
                            ${window.i18n.t('media.info.save_custom_date')}
                        </button>
                    </div>
                </div>
            `;
        } else {
            dateRowHtml = `<div class="info-row"><span class="flex-shrink-0">${window.i18n.t('media.info.custom_date')}</span><strong class="text-right">${dateFormatted}</strong></div>`;
        }

        let infoHTML = `
            <div class="info-row"><span class="flex-shrink-0">${window.i18n.t('media.info.filename')}</span><strong class="truncate ml-4 text-right min-w-0" title="${escapeHtml(media.filename)}">${escapeHtml(media.filename)}</strong></div>
            <div class="info-row"><span class="flex-shrink-0">${window.i18n.t('media.info.type')}</span><strong class="text-right">${media.file_type}</strong></div>
            <div class="info-row"><span class="flex-shrink-0">${window.i18n.t('media.info.size')}</span><strong class="text-right">${formatFileSize(media.file_size, 'long')}</strong></div>
            <div class="info-row"><span class="flex-shrink-0">${window.i18n.t('media.info.dimensions')}</span><strong class="text-right">${media.width}x${media.height}</strong></div>
            <div class="info-row items-center"><span class="flex-shrink-0">${window.i18n.t('media.info.rating')}</span>${isAdmin ? this.buildRatingSelectHtml(media.rating) : `<strong class="text-right">${media.rating}</strong>`}</div>
            ${dateRowHtml}
            <div class="info-row"><span class="flex-shrink-0">${window.i18n.t('media.info.uploaded')}</span><strong class="text-right">${new Date(media.uploaded_at).toLocaleDateString()}</strong></div>
            ${media.duration ? `<div class="info-row"><span class="flex-shrink-0">${window.i18n.t('media.info.duration')}</span><strong class="text-right">${this.formatDuration(media.duration)}</strong></div>` : ''}
        `;

        if (isAdmin) {
            const sourceDisplayHtml = media.source
                ? `<a href="${escapeAttr(media.source)}" target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer"
                       class="text-primary hover:underline block truncate" title="${escapeHtml(media.source)}">
                        ${escapeHtml(media.source)}
                   </a>`
                : `<span class="text-secondary italic">${window.i18n.t('common.none')}</span>`;

            infoHTML += `
                <div class="info-row flex-col">
                    <div id="edit-source-toggle" class="flex justify-between items-center w-full cursor-pointer hover:text-primary transition-colors group select-none">
                        <span class="flex items-center gap-1.5 flex-shrink-0">
                            ${window.i18n.t('media.info.source')}
                            ${getChevronHtml('edit-source-chevron')}
                        </span>
                        <strong class="truncate min-w-0 text-right flex-1 ml-4">
                            ${sourceDisplayHtml}
                        </strong>
                    </div>
                    <div id="edit-source-content" style="display: none;" class="w-full mt-2">
                        <input type="url" id="source-input" placeholder="https://example.com/source"
                            class="w-full bg px-2 py-1 border text-xs focus:outline-none hover:border-primary transition-colors focus:border-primary">
                        <button id="save-source-btn" class="btn-primary w-full px-3 py-1 mt-2 cursor-pointer" style="display: none;">
                            ${window.i18n.t('media.info.save_source')}
                        </button>
                    </div>
                </div>
            `;
        } else if (media.source) {
            infoHTML += `
                <div class="info-row">
                    <span class="flex-shrink-0 mr-4">${window.i18n.t('media.info.source')}</span>
                    <strong class="truncate min-w-0 text-right flex-1">
                        <a href="${escapeAttr(media.source)}" target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer"
                           class="text-primary hover:underline block truncate" title="${escapeHtml(media.source)}">
                            ${escapeHtml(media.source)}
                        </a>
                    </strong>
                </div>
            `;
        }

        this.el('media-info-content').innerHTML = infoHTML;
    }

    renderTags(media, options = {}) {
        const { clickable = true } = options;
        const container = this.el('tags-container');
        const groups = { artist: [], character: [], copyright: [], general: [], meta: [] };

        (media.tags || []).forEach(tag => {
            if (groups[tag.category]) {
                groups[tag.category].push(tag);
            }
        });

        let html = '';
        Object.entries(groups).forEach(([category, tags]) => {
            if (!tags.length) return;

            tags.sort((a, b) => a.name.localeCompare(b.name));

            html += `
                <div class="tag-category">
                    <h4>${category}</h4>
                    <div class="tag-list">
                        ${tags.map(tag => {
                const tagIdAttr = tag.id != null ? ` data-tag-id="${escapeHtml(String(tag.id))}"` : '';
                return clickable
                    ? `<a href="/?q=${encodeURIComponent(tag.name)}" class="tag ${category} tag-text"${tagIdAttr} data-tag-rating="${tag.rating || 'none'}">${tag.name}</a>`
                    : `<span class="tag ${category} tag-text"${tagIdAttr} data-tag-rating="${tag.rating || 'none'}">${tag.name}</span>`;
            }).join('')}
                    </div>
                </div>
            `;
        });

        container.innerHTML = html || '<p class="text-xs text-secondary mb-3">' + window.i18n.t('common.no_tags') + '</p>';
    }

    async renderAIMetadata(media, options = {}) {
        const { showControls = false } = options;
        const section = this.el('ai-metadata-section');
        const content = this.el('ai-metadata-content');
        const appendBtn = this.el('append-ai-tags-btn');
        const aiMetadataShareToggle = this.el('ai-metadata-share-toggle');

        try {
            let url = `/api/media/${media.id}/metadata`;
            if (options.isShared && media.share_uuid) {
                url = `/api/shared/${media.share_uuid}/metadata`;
            } else if (options.isShared && this.shareUuid) {
                // Fallback if media object doesn't have share_uuid but the viewer does
                url = `/api/shared/${this.shareUuid}/metadata`;
            }

            const res = await fetch(url);
            if (!res.ok) {
                this.hideAIMetadata(section, appendBtn, aiMetadataShareToggle);
                return;
            }

            const metadata = await res.json();
            const aiData = AITagUtils.extractAIData(metadata);

            if (!aiData || Object.keys(aiData).length === 0) {
                this.hideAIMetadata(section, appendBtn, aiMetadataShareToggle);
                return;
            }

            if (showControls) {
                if (aiMetadataShareToggle) aiMetadataShareToggle.style.display = 'block';
                if (appendBtn) appendBtn.style.display = 'block';
            }

            const generatedHTML = this.generateAIMetadataHTML(aiData);
            content.innerHTML = generatedHTML;
            section.style.display = 'block';
            this.setupAIMetadataEvents(content);
        } catch (e) {
            console.error('Error rendering AI metadata:', e);
            this.hideAIMetadata(section, appendBtn, aiMetadataShareToggle);
        }
    }

    hideAIMetadata(section, appendBtn, aiMetadataShareToggle) {
        if (section) section.style.display = 'none';
        if (appendBtn) appendBtn.style.display = 'none';
        if (aiMetadataShareToggle) aiMetadataShareToggle.style.display = 'none';
    }

    generateAIMetadataHTML(aiData) {
        let html = '';

        for (const [key, value] of Object.entries(aiData)) {
            if (value === null || value === undefined || value === '') continue;
            if (key === 'prompt_tags') continue;

            const sectionTitle = escapeHtml(this.formatKey(key));

            if (key === 'workflow') {
                let wfVal = value;
                if (typeof wfVal === 'string') {
                    try {
                        wfVal = JSON.parse(wfVal);
                    } catch { }
                }
                html += `<div class="ai-section not-last:mb-2"><h4 class="text-xs font-bold text">${sectionTitle}</h4><div class="text">${this.formatValue(wfVal, true)}</div></div>`;
            } else if (key === 'additional_parameters') {
                let paramsVal = value;
                if (typeof paramsVal === 'string') {
                    try {
                        paramsVal = JSON.parse(paramsVal);
                    } catch { }
                }
                if (this.isPlainObject(paramsVal)) {
                    let rowsHtml = '';
                    for (const [subKey, subValue] of Object.entries(paramsVal)) {
                        if (subValue === null || subValue === undefined || subValue === '') continue;
                        rowsHtml += `<div class="ai-data-row"><span class="text-secondary">${escapeHtml(this.formatKey(subKey))}:</span><div class="text">${this.formatValue(subValue, false)}</div></div>`;
                    }
                    if (rowsHtml) {
                        const chevronHtml = (typeof window !== 'undefined' && window.Icons?.chevronDown)
                            ? window.Icons.chevronDown({ size: 14, class: 'ai-heading-chevron transition-transform duration-200 flex-shrink-0' })
                            : '<svg width="14" height="14" viewBox="0 0 24 24" class="ai-heading-chevron transition-transform duration-200 flex-shrink-0"><use href="#icon-chevron-down"></use></svg>';

                        html += `<div class="ai-section not-last:mb-2">`;
                        html += `<button type="button" class="ai-heading-toggle w-full flex justify-between items-center text-left hover:text-primary transition-colors cursor-pointer">`;
                        html += `<span class="text-xs font-bold">${sectionTitle}</span>`;
                        html += chevronHtml;
                        html += `</button>`;
                        html += `<div class="ai-heading-content" style="display: none;">${rowsHtml}</div>`;
                        html += `</div>`;
                    }
                }
            } else if (this.isPlainObject(value)) {
                let rowsHtml = '';
                for (const [subKey, subValue] of Object.entries(value)) {
                    if (subValue === null || subValue === undefined || subValue === '') continue;
                    rowsHtml += `<div class="ai-data-row"><span class="text-secondary">${escapeHtml(this.formatKey(subKey))}:</span><div class="text">${this.formatValue(subValue, false)}</div></div>`;
                }
                if (rowsHtml) {
                    html += `<div class="ai-section not-last:mb-2"><h4 class="text-xs font-bold text">${sectionTitle}</h4><div>${rowsHtml}</div></div>`;
                }
            } else {
                html += `<div class="ai-section not-last:mb-2"><h4 class="text-xs font-bold text">${sectionTitle}</h4><div class="text">${this.formatValue(value, true)}</div></div>`;
            }
        }

        return html;
    }

    setupAIMetadataEvents(content) {
        if (!content) {
            content = this.el('ai-metadata-content');
        }
        if (!content) return;

        // Use a namespaced handler reference for clean removal
        if (this._aiMetadataClickHandler) {
            content.removeEventListener('click', this._aiMetadataClickHandler);
        }

        this._aiMetadataClickHandler = (e) => {
            const headingBtn = e.target.closest('.ai-heading-toggle');
            if (headingBtn) {
                const wrapper = headingBtn.closest('.ai-section');
                const contentDiv = wrapper?.querySelector('.ai-heading-content');
                const chevron = headingBtn.querySelector('.ai-heading-chevron');

                if (contentDiv) {
                    const isHidden = contentDiv.style.display === 'none';
                    contentDiv.style.display = isHidden ? '' : 'none';
                    if (chevron) {
                        chevron.style.transform = isHidden ? 'rotate(180deg)' : 'rotate(0deg)';
                    }
                }
                return;
            }

            const btn = e.target.closest('.ai-toggle-btn');
            if (!btn) return;

            const wrapper = btn.closest('.ai-expandable-wrapper');
            const textDiv = wrapper?.querySelector(':scope > .ai-text-content') || wrapper?.querySelector('.ai-text-content');

            if (textDiv) {
                const isCollapsed = textDiv.classList.contains('is-collapsed');

                if (isCollapsed) {
                    textDiv.classList.remove('is-collapsed');
                    if (textDiv.dataset.hiddenCollapse === 'true') {
                        textDiv.style.display = '';
                    }
                    btn.classList.add('is-expanded');
                    btn.textContent = window.i18n.t('media.ai_metadata.show_less');
                } else {
                    textDiv.classList.add('is-collapsed');
                    if (textDiv.dataset.hiddenCollapse === 'true') {
                        textDiv.style.display = 'none';
                    }
                    btn.classList.remove('is-expanded');
                    btn.textContent = window.i18n.t('media.ai_metadata.show_more');
                }
            }
        };

        content.addEventListener('click', this._aiMetadataClickHandler);
    }

    // Utility methods

    isPlainObject(value) {
        return typeof value === 'object' &&
            value !== null &&
            !Array.isArray(value) &&
            Object.prototype.toString.call(value) === '[object Object]';
    }

    formatKey(key) {
        // First, handle snake_case and camelCase conversion to spaces
        let formatted = key
            .replace(/_/g, ' ')
            .replace(/([a-z])([A-Z])/g, '$1 $2')
            .trim();

        // Title case each word
        formatted = formatted.replace(/\b\w/g, c => c.toUpperCase());

        // Apply specific formatting rules (only need each once now)
        const replacements = {
            'Cfg Scale': 'CFG Scale',
            'Cfgscale': 'CFG Scale',
            'Vae': 'VAE',
            'Aspectratio': 'Aspect Ratio',
            'Automaticvae': 'Automatic VAE',
            'Negativeprompt': 'Negative Prompt',
            'Loras': 'LoRAs',
            'Lora': 'LoRA'
        };

        for (const [search, replace] of Object.entries(replacements)) {
            formatted = formatted.replace(new RegExp(search, 'g'), replace);
        }

        return formatted;
    }

    formatValue(value, isExpandable = true) {
        if (value === null || value === undefined) {
            return '<span class="text-secondary text-xs italic">' + window.i18n.t('admin.stats.empty_albums') + '</span>';
        }

        if (typeof value === 'boolean') {
            return value
                ? '<span class="text text-xs">' + window.i18n.t('common.yes') + '</span>'
                : '<span class="text text-xs">' + window.i18n.t('common.no') + '</span>';
        }

        if (Array.isArray(value)) {
            if (value.length === 0) {
                return '<span class="text-secondary text-xs italic">' + window.i18n.t('common.none') + '</span>';
            }

            // Handle arrays of objects (like LoRAs)
            if (value.some(v => this.isPlainObject(v))) {
                const items = value.map(v => {
                    if (this.isPlainObject(v)) {
                        // Format object entries nicely
                        const parts = Object.entries(v)
                            .map(([k, val]) => `${escapeHtml(this.formatKey(k))}: ${escapeHtml(String(val))}`)
                            .join(', ');
                        return parts;
                    }
                    return escapeHtml(String(v));
                });
                return items.map(item => `<div class="text-xs mb-1">${item}</div>`).join('');
            }

            // Simple array of primitives
            return escapeHtml(value.map(v => String(v)).join(', '));
        }

        if (this.isPlainObject(value)) {
            try {
                const jsonStr = JSON.stringify(value, null, 2);
                const escaped = escapeHtml(jsonStr);
                const lineCount = (jsonStr.match(/\n/g) || []).length;
                const needsExpansion = isExpandable && (jsonStr.length > 200 || lineCount > 4);

                if (needsExpansion) {
                    return `<div class="ai-expandable-wrapper"><div class="ai-text-content ai-structured-content is-collapsed" data-hidden-collapse="true" style="display: none;"><pre class="bg p-2 text-xs overflow-x-auto max-h-60 leading-tight"><code>${escaped}</code></pre></div><button type="button" class="ai-toggle-btn cursor-pointer">${window.i18n.t('media.ai_metadata.show_more')}</button></div>`;
                }

                return `<pre class="bg p-2 text-xs overflow-x-auto max-h-60 leading-tight"><code>${escaped}</code></pre>`;
            } catch {
                return '<span class="text-secondary text-xs italic">[Complex Object]</span>';
            }
        }

        const str = String(value);
        const escaped = escapeHtml(str);
        const lineCount = (str.match(/\n/g) || []).length;
        const needsExpansion = isExpandable && (str.length > 200 || lineCount > 4);

        if (needsExpansion) {
            return `<div class="ai-expandable-wrapper"><div class="ai-text-content is-collapsed">${escaped}</div><button type="button" class="ai-toggle-btn cursor-pointer">${window.i18n.t('media.ai_metadata.show_more')}</button></div>`;
        }

        return `<div class="ai-text-content">${escaped}</div>`;
    }

    formatDuration(seconds) {
        if (!seconds || seconds < 0) return '0:00';

        const minutes = Math.floor(seconds / 60);
        const secs = Math.floor(seconds % 60);
        return `${minutes}:${String(secs).padStart(2, '0')}`;
    }
}

// Global function for expand/collapse functionality
window.toggleExpand = function (id) {
    const truncated = document.getElementById(id + '-truncated');
    const full = document.getElementById(id + '-full');

    if (full && truncated) {
        if (full.style.display === 'none') {
            truncated.style.display = 'none';
            full.style.display = 'inline';
        } else {
            truncated.style.display = 'inline';
            full.style.display = 'none';
        }
    }
};
