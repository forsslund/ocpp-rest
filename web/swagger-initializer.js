// Starts Swagger UI on the documentation page (web/docs.html). A file of its
// own because the page's Content-Security-Policy allows no inline script.
// Swagger UI itself is vendored, unchanged, in web/vendor/.
window.addEventListener("load", function () {
  document.body.style.margin = "0";
  window.ui = SwaggerUIBundle({
    // Relative to the page: /openapi.yaml on a gateway, the file beside
    // index.html on GitHub Pages.
    url: "openapi.yaml",
    dom_id: "#swagger-ui",
    presets: [SwaggerUIBundle.presets.apis],
    layout: "BaseLayout",
    deepLinking: true,              // #/tag/operationId addresses an operation
    docExpansion: "list",           // tags open, operations collapsed
    defaultModelsExpandDepth: 0,    // the Models section collapsed
    filter: true,                   // a box that filters the tags
    // For reading only: no "Try it out" on any method. On GitHub Pages there
    // is no gateway to call, and on a gateway the key controls real charge
    // boxes; use curl (README) for that.
    supportedSubmitMethods: [],
    // Never ask validator.swagger.io about the spec.
    validatorUrl: null,
  });
});
