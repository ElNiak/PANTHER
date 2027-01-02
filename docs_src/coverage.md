---
hide:
  - navigation
  - toc
---

# Test Coverage

Which lines of PANTHER its unit tests run, measured when this site was built. A file's name opens its source. A table that is wider than the page scrolls sideways.

<div style="overflow-x: auto">
<!-- mkdocs-coverage -->
</div>

<script>
// The plugin's frame cannot scroll and hides what does not fit its width. As
// wide as the report it holds, it scrolls inside the element around it.
coviframe.addEventListener("load", () => {
  coviframe.style.minWidth = "";
  const report = coviframe.contentDocument.documentElement;
  coviframe.style.minWidth = report.scrollWidth + "px";
  resizeIframe();
});
</script>
