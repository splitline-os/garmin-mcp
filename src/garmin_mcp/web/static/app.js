(function () {
    'use strict';

    var THEME_KEY = 'splitline-garmin-theme';
    var THEME_ORDER = ['system', 'light', 'dark'];
    var mediaQuery = window.matchMedia('(prefers-color-scheme: dark)');

    function applyTheme(mode) {
        var isDark = mode === 'dark' || (mode === 'system' && mediaQuery.matches);
        document.documentElement.classList.toggle('dark', isDark);
        var btn = document.getElementById('theme-toggle');
        if (btn) {
            btn.textContent = mode === 'system' ? 'Auto' : (mode === 'dark' ? 'Dark' : 'Light');
        }
    }

    var currentTheme = localStorage.getItem(THEME_KEY) || 'system';
    applyTheme(currentTheme);

    mediaQuery.addEventListener('change', function () {
        if ((localStorage.getItem(THEME_KEY) || 'system') === 'system') {
            applyTheme('system');
        }
    });

    var themeBtn = document.getElementById('theme-toggle');
    if (themeBtn) {
        themeBtn.addEventListener('click', function () {
            var cur = localStorage.getItem(THEME_KEY) || 'system';
            var next = THEME_ORDER[(THEME_ORDER.indexOf(cur) + 1) % THEME_ORDER.length];
            localStorage.setItem(THEME_KEY, next);
            applyTheme(next);
        });
    }

    function fallbackCopy(text) {
        var ta = document.createElement('textarea');
        ta.value = text;
        ta.setAttribute('readonly', '');
        ta.className = 'sr-copy-area';
        document.body.appendChild(ta);
        ta.focus();
        ta.select();
        var ok = false;
        try {
            ok = document.execCommand('copy');
        } catch (_err) {
            ok = false;
        } finally {
            document.body.removeChild(ta);
        }
        return ok;
    }

    function flashButton(btn, label) {
        var orig = btn.getAttribute('data-orig-label') || btn.textContent;
        btn.setAttribute('data-orig-label', orig);
        btn.textContent = label;
        window.setTimeout(function () {
            btn.textContent = orig;
        }, 1800);
    }

    function copyToClipboard(text, btn) {
        if (navigator.clipboard && window.isSecureContext) {
            navigator.clipboard.writeText(text).then(
                function () { flashButton(btn, 'Copied'); },
                function () {
                    flashButton(btn, fallbackCopy(text) ? 'Copied' : 'Copy manually');
                }
            );
            return;
        }
        flashButton(btn, fallbackCopy(text) ? 'Copied' : 'Copy manually');
    }

    document.addEventListener('click', function (event) {
        var target = event.target;
        if (!(target instanceof Element)) {
            return;
        }

        var copyBtn = target.closest('[data-copy], [data-copy-target]');
        if (copyBtn instanceof HTMLElement) {
            var literal = copyBtn.getAttribute('data-copy');
            if (literal !== null) {
                copyToClipboard(literal, copyBtn);
                return;
            }
            var targetId = copyBtn.getAttribute('data-copy-target');
            if (targetId) {
                var el = document.getElementById(targetId);
                if (el) {
                    copyToClipboard(el.textContent || '', copyBtn);
                }
            }
            return;
        }

        var tabBtn = target.closest('[data-tab-group]');
        if (tabBtn instanceof HTMLElement) {
            var group = tabBtn.getAttribute('data-tab-group');
            var key = tabBtn.getAttribute('data-tab-key');
            if (!group || !key) {
                return;
            }
            document.querySelectorAll('[data-tab-group="' + group + '"]').forEach(function (el) {
                var active = el === tabBtn;
                el.classList.toggle('active', active);
                el.setAttribute('aria-selected', active ? 'true' : 'false');
            });
            document.querySelectorAll('[data-panel-group="' + group + '"]').forEach(function (el) {
                el.classList.toggle('active', el.id === group + '-' + key);
            });
            return;
        }

        var confirmOpen = target.closest('[data-confirm-open]');
        if (confirmOpen instanceof HTMLElement) {
            var boxId = confirmOpen.getAttribute('data-confirm-open');
            var box = boxId ? document.getElementById(boxId) : null;
            if (box) {
                box.classList.remove('hidden');
            }
            return;
        }

        var confirmClose = target.closest('[data-confirm-close]');
        if (confirmClose instanceof HTMLElement) {
            var closeId = confirmClose.getAttribute('data-confirm-close');
            var closeBox = closeId ? document.getElementById(closeId) : null;
            if (closeBox) {
                closeBox.classList.add('hidden');
            }
        }
    });
})();
