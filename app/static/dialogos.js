(() => {
  "use strict";

  window.abrirDialogoPortal = ({titulo, mensaje, aceptar, campo, valor = ""}) => {
    const dialogo = document.createElement("dialog");
    dialogo.className = "modal dialogo-portal";
    dialogo.setAttribute("aria-labelledby", "dialogoPortalTitulo");
    dialogo.setAttribute("aria-describedby", "dialogoPortalMensaje");
    dialogo.innerHTML = `
      <form method="dialog">
        <h2 id="dialogoPortalTitulo"></h2>
        <p class="modal-aviso" id="dialogoPortalMensaje"></p>
        <label hidden><span></span><input type="text"></label>
        <div class="modal-actions">
          <button type="button">Cancelar</button>
          <button type="submit" value="aceptar"></button>
        </div>
      </form>`;
    const entrada = dialogo.querySelector("input");
    const cancelar = dialogo.querySelector('button[type="button"]');
    dialogo.querySelector("h2").textContent = titulo;
    dialogo.querySelector("p").textContent = mensaje;
    dialogo.querySelector('button[type="submit"]').textContent = aceptar;
    if (campo) {
      entrada.parentElement.hidden = false;
      entrada.previousElementSibling.textContent = campo;
      entrada.value = valor;
    }
    const foco = campo ? entrada : cancelar;
    foco.autofocus = true;
    cancelar.onclick = () => dialogo.close();

    return new Promise(resolve => {
      dialogo.addEventListener("close", () => {
        dialogo.remove();
        resolve(dialogo.returnValue === "aceptar" ? (campo ? entrada.value : true) : null);
      }, {once: true});
      document.body.appendChild(dialogo);
      dialogo.showModal();
    });
  };
})();
