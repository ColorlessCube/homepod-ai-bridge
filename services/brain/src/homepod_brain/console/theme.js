// 在页面画出来之前就定好深浅色，不然手动选过的会先闪一下系统的颜色。
document.documentElement.dataset.theme = localStorage.theme ?? '';
