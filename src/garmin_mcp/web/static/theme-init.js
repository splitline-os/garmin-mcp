(function () {
    var saved = localStorage.getItem('splitline-garmin-theme') || 'system';
    var prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
    if (saved === 'dark' || (saved === 'system' && prefersDark)) {
        document.documentElement.classList.add('dark');
    }
})();
