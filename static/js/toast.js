/* 全站统一轻提示（顶部居中悬浮，4 秒自动消失，点击可提前关闭）
 * 用法：toast('已保存', 'success' | 'error' | 'info')
 *   success 绿色 ｜ error 红色 ｜ info 橙黄（缺省）
 * 自己注入样式，页面只引这一个 js，不需要再引 css。
 * {% static 'js/toast.js' %} 引用
 */
(function () {
    if (window.toast) return;

    var STYLE_ID = 'global-toast-style';
    if (!document.getElementById(STYLE_ID)) {
        var style = document.createElement('style');
        style.id = STYLE_ID;
        style.textContent = [
            '#global-toast-box{position:fixed;top:18px;left:50%;transform:translateX(-50%);z-index:10001;display:flex;flex-direction:column;align-items:center;gap:8px;pointer-events:none;}',
            '.g-toast{pointer-events:auto;min-width:160px;max-width:70vw;padding:9px 16px;border-radius:10px;font-size:13.5px;line-height:1.5;color:#fff;box-shadow:0 6px 20px rgba(0,0,0,.18);opacity:0;transform:translateY(-8px);transition:opacity .25s ease,transform .25s ease;cursor:pointer;word-break:break-word;}',
            '.g-toast.show{opacity:1;transform:translateY(0);}',
            '.g-toast.success{background:#34a853;}',
            '.g-toast.error{background:#e5484d;}',
            '.g-toast.info{background:#ffc53d;color:#3d2c00;}',
            '@media (max-width:520px){.g-toast{font-size:13px;padding:8px 13px;}}'
        ].join('');
        document.head.appendChild(style);
    }

    function box() {
        var el = document.getElementById('global-toast-box');
        if (!el) {
            el = document.createElement('div');
            el.id = 'global-toast-box';
            document.body.appendChild(el);
        }
        return el;
    }

    window.toast = function (message, type) {
        if (!message) return;
        var t = (type === 'success' || type === 'error' || type === 'info') ? type : 'info';
        var item = document.createElement('div');
        item.className = 'g-toast ' + t;
        item.textContent = String(message);
        box().appendChild(item);
        requestAnimationFrame(function () { item.classList.add('show'); });
        var done = false;
        function hide() {
            if (done) return;
            done = true;
            item.classList.remove('show');
            setTimeout(function () { item.remove(); }, 300);
        }
        var timer = setTimeout(hide, 4000);
        item.addEventListener('click', function () { clearTimeout(timer); hide(); });
    };
})();