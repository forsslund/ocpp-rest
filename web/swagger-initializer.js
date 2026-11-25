// Starts Swagger UI on the documentation page (web/docs.html). A file of its
// own because the page's Content-Security-Policy allows no inline script.
// Swagger UI itself is vendored, unchanged, in web/vendor/.
//
// The same page is shown in two places, and behaves differently in them:
//
// - On a gateway, at /docs (or /api/docs behind a proxy prefix): "Try it out"
//   and "Authorize" are on, and requests go to the gateway that served the
//   page. Someone who cloned the repository and started it with the simulator
//   can try the API from the page.
// - Anywhere else (GitHub Pages, a plain file server): there is no gateway to
//   call, so the page is for reading: no "Try it out", no "Authorize".
window.addEventListener("load", function () {
  document.body.style.margin = "0";
  var onGateway = /\/docs$/.test(window.location.pathname);

  // On a gateway: replace the spec's example server (127.0.0.1:8080) with
  // the address this page came from, so "Try it out" calls this gateway,
  // also on another port or behind a proxy prefix.
  function ThisGatewayAsServer() {
    var here = new URL(".", window.location.href).href.replace(/\/$/, "");
    return {
      statePlugins: {
        spec: {
          wrapActions: {
            updateJsonSpec: function (original) {
              return function (spec) {
                spec.servers = [{ url: here, description: "The gateway that serves this page" }];
                return original(spec);
              };
            },
          },
        },
      },
    };
  }

  // Elsewhere: no Authorize button. Swagger UI has no setting for it; its
  // maintainers' answer is a plugin that replaces the button component.
  function NoAuthorizeButton() {
    return {
      wrapComponents: {
        authorizeBtn: function () { return function () { return null; }; },
      },
    };
  }

  if (!onGateway) document.getElementById("read-only-note").hidden = false;

  window.ui = SwaggerUIBundle({
    // Relative to the page: /openapi.yaml on a gateway, the file beside
    // index.html on GitHub Pages.
    url: "openapi.yaml",
    dom_id: "#swagger-ui",
    presets: [SwaggerUIBundle.presets.apis],
    plugins: [onGateway ? ThisGatewayAsServer : NoAuthorizeButton],
    layout: "BaseLayout",
    deepLinking: true,              // #/tag/operationId addresses an operation
    docExpansion: "list",           // tags open, operations collapsed
    defaultModelsExpandDepth: 0,    // the Models section collapsed
    filter: true,                   // a box that filters the tags
    // "Try it out" on every method on a gateway, on none elsewhere. The key
    // typed under "Authorize" stays in the page's memory (not stored) and is
    // sent only to this gateway.
    supportedSubmitMethods: onGateway ? ["get", "put", "post", "delete", "patch"] : [],
    // Never ask validator.swagger.io about the spec.
    validatorUrl: null,
  });
});
