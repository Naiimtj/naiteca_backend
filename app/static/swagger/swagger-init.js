// A file instead of an inline script, so Swagger UI works under Naiteca's strict Content-Security-Policy.
(() => {
  const container = document.getElementById('swagger-ui');
  window.ui = SwaggerUIBundle({
    url: container.dataset.openapiUrl,
    dom_id: '#swagger-ui',
    layout: 'BaseLayout',
    deepLinking: true,
    showExtensions: true,
    showCommonExtensions: true,
    presets: [
      SwaggerUIBundle.presets.apis,
      SwaggerUIBundle.SwaggerUIStandalonePreset,
    ],
  });
})();
