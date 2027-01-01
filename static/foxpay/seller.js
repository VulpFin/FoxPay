// On a phone the tab rows scroll sideways, so start with the current tab in view.
document.querySelectorAll(".account-tabs a[aria-current='page']").forEach(function (tab) {
  var row = tab.parentElement;
  row.scrollLeft = tab.offsetLeft - row.offsetLeft - (row.clientWidth - tab.offsetWidth) / 2;
});
