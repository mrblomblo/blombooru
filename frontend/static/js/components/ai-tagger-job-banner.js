class AITaggerJobBanner {
    constructor() {
        this.bannerEl = document.getElementById('ai-tagger-job-banner');
        this.pollTimer = null;
        this.bannerJobs = [];
        this.activeCount = 0;
        this.reviewModal = null;
        this._loadingScriptsPromise = null;
        this._isFetching = false;
        this._pendingRefresh = false;
        this._lastBannerKey = '';

        if (!this.bannerEl) return;

        window.addEventListener('aiTaggerJobsUpdated', () => this.refresh());
        document.addEventListener('visibilitychange', () => {
            if (!document.hidden) {
                this.refresh();
            }
        });

        this.refresh();
    }

    _canPoll() {
        return Boolean(this.bannerEl);
    }

    _schedulePoll() {
        if (this.pollTimer) {
            clearInterval(this.pollTimer);
            this.pollTimer = null;
        }
        if (this.activeCount > 0 && this._canPoll()) {
            this.pollTimer = setInterval(() => {
                if (!document.hidden) {
                    this.refresh();
                }
            }, 5000);
        }
    }

    async refresh() {
        if (!this._canPoll()) return;
        if (this._isFetching) {
            this._pendingRefresh = true;
            return;
        }

        this._isFetching = true;
        try {
            const res = await fetch('/api/ai-tagger/jobs');
            if (!res.ok) {
                if (res.status === 401 || res.status === 403) {
                    this.activeCount = 0;
                    this.bannerJobs = [];
                    this.render();
                    this._schedulePoll();
                }
                return;
            }
            const data = await res.json();
            this.activeCount = data.active_count || 0;
            this.bannerJobs = Array.isArray(data.banner_jobs) ? data.banner_jobs : [];
            this.render();
            this._schedulePoll();
        } catch (e) {
            // Non-fatal background check
        } finally {
            this._isFetching = false;
            if (this._pendingRefresh) {
                this._pendingRefresh = false;
                this.refresh();
            }
        }
    }

    _isReviewable(job) {
        return job && job.status === 'completed' && (job.has_predictions || (job.tagged || 0) > 0);
    }

    render() {
        if (!this.bannerEl) return;
        if (!this.bannerJobs || this.bannerJobs.length === 0) {
            this._lastBannerKey = '';
            this.bannerEl.style.display = 'none';
            this.bannerEl.innerHTML = '';
            return;
        }

        const jobs = this.bannerJobs;
        const single = jobs.length === 1 ? jobs[0] : null;
        const reviewableJob = jobs.find(j => this._isReviewable(j)) || null;
        const isFailure = single && single.status === 'failed';

        let message = '';
        if (single) {
            if (isFailure) {
                const errMsg = single.error ? window.i18n.t(single.error) : window.i18n.t('notifications.error_occurred');
                message = window.i18n.t('bulk_modal.wd_tagger.banner_failed', { error: errMsg });
            } else if (this._isReviewable(single)) {
                message = window.i18n.t('bulk_modal.wd_tagger.banner_finished', {
                    tagged: single.tagged || 0,
                    skipped: single.skipped || 0
                });
            } else {
                message = window.i18n.t('bulk_modal.wd_tagger.banner_finished_no_tags');
            }
        } else {
            message = window.i18n.t('bulk_modal.wd_tagger.banner_multiple_finished', {
                count: jobs.length
            });
        }

        const iconHTML = isFailure
            ? window.Icons.warning({ size: 16, class: 'text-danger shrink-0', extra: 'aria-hidden="true"' })
            : window.Icons.success({ size: 16, class: 'text-primary shrink-0', extra: 'aria-hidden="true"' });

        const showManageLink = !single || !this._isReviewable(single);
        const manageHref = '/admin?tab=content#ai-tagger-jobs';

        this.bannerEl.innerHTML = `
            <div class="relative container mx-auto px-4 py-2 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2 text-xs">
                <div class="flex items-center gap-2 min-w-0 min-h-[28px] sm:min-h-0 sm:flex-1 pr-9 sm:pr-0">
                    ${iconHTML}
                    <span class="font-medium break-words min-w-0">${escapeHtml(message)}</span>
                </div>
                <div class="flex items-center gap-2 shrink-0 w-full sm:w-auto">
                    ${reviewableJob ? `
                        <button type="button" id="ai-tagger-banner-review-btn"
                            class="btn-primary flex-1 sm:flex-none px-3 py-1.5 min-h-[34px] sm:min-h-0 text-xs font-medium cursor-pointer"
                            data-job-id="${escapeAttr(reviewableJob.id)}">
                            ${escapeHtml(single ? window.i18n.t('common.review') : window.i18n.t('common.review_latest'))}
                        </button>
                    ` : ''}
                    ${showManageLink ? `
                        <a href="${manageHref}"
                            class="btn-dark flex-1 sm:flex-none px-3 py-1.5 min-h-[34px] sm:min-h-0 text-xs cursor-pointer">
                            ${escapeHtml(window.i18n.t('common.manage'))}
                        </a>
                    ` : ''}
                    <button type="button" id="ai-tagger-banner-dismiss-btn"
                        class="btn-dark p-1.5 min-w-[28px] min-h-[28px] text-secondary hover:text cursor-pointer absolute top-2 right-4 sm:static"
                        aria-label="${escapeAttr(window.i18n.t('common.close'))}"
                        title="${escapeAttr(window.i18n.t('common.close'))}">
                        ${window.Icons.close({ size: 14, extra: 'aria-hidden="true"' })}
                    </button>
                </div>
            </div>
        `;
        this.bannerEl.style.display = 'block';

        const bannerKey = jobs.map(j => `${j.id}:${j.status}`).join(',');
        if (bannerKey !== this._lastBannerKey) {
            this._lastBannerKey = bannerKey;
            const header = document.getElementById('main-header');
            if (header) header.classList.remove('-translate-y-full');
        }

        const reviewBtn = document.getElementById('ai-tagger-banner-review-btn');
        if (reviewBtn) {
            reviewBtn.addEventListener('click', () => {
                const jobId = reviewBtn.dataset.jobId;
                if (jobId) this.openReviewModal(jobId);
            });
        }

        const dismissBtn = document.getElementById('ai-tagger-banner-dismiss-btn');
        if (dismissBtn) {
            dismissBtn.addEventListener('click', () => this.dismissAllVisible());
        }
    }

    async dismissAllVisible() {
        const ids = this.bannerJobs.map(j => j.id);
        this.bannerJobs = [];
        this.render();
        await Promise.all(ids.map(id =>
            fetch(`/api/ai-tagger/jobs/${encodeURIComponent(id)}/dismiss-banner`, { method: 'POST' }).catch(() => { })
        ));
        window.dispatchEvent(new CustomEvent('aiTaggerJobsUpdated'));
    }

    _loadScript(src) {
        return new Promise((resolve, reject) => {
            const script = document.createElement('script');
            script.src = src;
            script.onload = () => resolve();
            script.onerror = () => reject(new Error(`Failed to load ${src}`));
            document.body.appendChild(script);
        });
    }

    async ensureModalLoaded() {
        if (typeof BulkWDTaggerModal !== 'undefined') return;
        if (this._loadingScriptsPromise) return this._loadingScriptsPromise;

        const v = window.CACHE_BUSTER ? `?v=${encodeURIComponent(window.CACHE_BUSTER)}` : '';
        const deps = [
            { check: () => typeof FullscreenMediaViewer !== 'undefined', src: `/static/js/components/fullscreen-mediaviewer.js${v}` },
            { check: () => typeof TagInputHelper !== 'undefined', src: `/static/js/components/tag-input-helper.js${v}` },
            { check: () => typeof BulkTagModalBase !== 'undefined', src: `/static/js/bulk/bulk-tag-modal-base.js${v}` },
            { check: () => typeof BulkWDTaggerModal !== 'undefined', src: `/static/js/bulk/bulk-wd-tagger-modal.js${v}` },
        ];

        this._loadingScriptsPromise = (async () => {
            for (const dep of deps) {
                if (!dep.check()) {
                    await this._loadScript(dep.src);
                }
            }
        })();

        try {
            await this._loadingScriptsPromise;
        } finally {
            this._loadingScriptsPromise = null;
        }
    }

    async openReviewModal(jobId) {
        try {
            await this.ensureModalLoaded();
            if (!this.reviewModal) {
                this.reviewModal = new BulkWDTaggerModal({
                    onSave: () => {
                        if (window.gallery && typeof window.gallery.loadContent === 'function') {
                            window.gallery.loadContent();
                        } else if (window.albumPage && typeof window.albumPage.loadContent === 'function') {
                            window.albumPage.loadContent();
                        } else if (window.mediaPage && typeof window.mediaPage.loadMedia === 'function') {
                            window.mediaPage.loadMedia();
                        }
                    }
                });
            }
            await this.reviewModal.reviewJob(jobId);
        } catch (e) {
            console.error('Failed to open AI tagger review modal:', e);
            app.showNotification(window.i18n.t('notifications.error_occurred'), 'error');
        }
    }
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
        window.aiTaggerBanner = new AITaggerJobBanner();
    });
} else {
    window.aiTaggerBanner = new AITaggerJobBanner();
}
