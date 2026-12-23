/* Stock Helados — combos buscables sin dependencias.
 *
 * Markup esperado (renderizado por la macro `combo` de _macros.html o a mano):
 *   <div class="combo" data-name="categoria_id" data-options='[{"id":1,"nombre":"Cone"}]'
 *        [data-multi="1"]     -> multiselección (chips)
 *        [data-create="1"]    -> permite "➕ Crear «xxx»" (alta rápida)
 *        [data-submit="1"]    -> reenvía el form al cambiar (filtros)
 *        [data-clear="1"]     -> ofrece "— Limpiar —" (simple)
 *        [data-align="1"]     -> mantiene un hidden siempre presente (filas de venta,
 *                                preserva el alineamiento por índice de getlist())
 *        [data-selected="1,2"] [data-placeholder="…"] [data-create-name="sabor_nueva"]>
 *
 * Emite "combo-change" (bubbling) cada vez que cambia la selección.
 */
(function () {
  "use strict";

  function norm(s) {
    return (s || "").toString().toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, "");
  }
  function esc(s) {
    return (s || "").toString().replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function init(el, override) {
    if (el._combo) return el._combo;
    var opts = [];
    try { opts = JSON.parse(el.dataset.options || "[]"); } catch (e) { opts = []; }
    if (override && override.options) opts = override.options;

    var st = {
      name: el.dataset.name || "",
      multi: el.dataset.multi === "1",
      create: el.dataset.create === "1",
      submit: el.dataset.submit === "1",
      clear: el.dataset.clear === "1",
      align: el.dataset.align === "1",
      placeholder: el.dataset.placeholder || "Elegí…",
      createName: el.dataset.createName || (stName(el) + "_nueva"),
      opciones: opts,
      sel: [],
    };
    (el.dataset.selected || "").split(",").filter(Boolean).forEach(function (v) {
      var o = opts.find(function (x) { return String(x.id) === v.trim(); });
      if (o) st.sel.push({ id: o.id, nombre: o.nombre });
    });
    el._combo = st;

    el.innerHTML =
      '<div class="combo-box" tabindex="0">' +
        '<div class="combo-label"></div>' +
        '<span class="combo-caret" aria-hidden="true">▾</span>' +
      '</div>' +
      '<div class="combo-panel hidden">' +
        '<input type="text" class="combo-search" placeholder="Buscar por nombre…" autocomplete="off">' +
        '<div class="combo-list"></div>' +
      '</div>';

    var box = el.querySelector(".combo-box");
    var panel = el.querySelector(".combo-panel");
    var search = el.querySelector(".combo-search");
    var list = el.querySelector(".combo-list");

    function cerrar() { panel.classList.add("hidden"); search.value = ""; }
    function abrir() { panel.classList.remove("hidden"); renderList(); search.focus(); }

    function renderList() {
      var termo = norm(search.value);
      var items = st.opciones.filter(function (o) {
        return !termo || norm(o.nombre).indexOf(termo) >= 0;
      });
      var html = "";
      if (st.clear) html += '<div class="combo-item combo-clear">— Limpiar —</div>';
      html += items.map(function (o) {
        var activo = st.sel.some(function (s) { return !s.nueva && String(s.id) === String(o.id); });
        return '<div class="combo-item' + (activo ? " activo" : "") + '" data-id="' + esc(o.id) + '">' +
          esc(o.nombre) + (activo ? " ✓" : "") + "</div>";
      }).join("");
      var texto = search.value.trim();
      if (st.create && texto && !items.some(function (o) { return norm(o.nombre) === norm(texto); })) {
        html += '<div class="combo-item combo-new" data-nueva="' + esc(texto) + '">' +
          '➕ Crear «' + esc(texto) + '»</div>';
      }
      if (!html) html = '<div class="combo-empty">Sin resultados</div>';
      list.innerHTML = html;
    }

    function marcar(interno) {  // sincroniza hidden inputs + UI
      el.querySelectorAll("input.combo-stored").forEach(function (i) { i.remove(); });
      st.sel.forEach(function (s) {
        var inp = document.createElement("input");
        inp.type = "hidden";
        inp.className = "combo-stored";
        inp.name = s.nueva ? st.createName : st.name;
        inp.value = s.nueva ? s.nombre : s.id;
        el.appendChild(inp);
      });
      if (!st.sel.length && st.align) {
        // fila vacía: mantener el campo para que getlist() siga alineado por índice
        var vacio = document.createElement("input");
        vacio.type = "hidden";
        vacio.className = "combo-stored";
        vacio.name = st.name;
        vacio.value = "";
        el.appendChild(vacio);
      }
      var label = el.querySelector(".combo-label");
      if (!st.sel.length) {
        label.innerHTML = '<span class="combo-ph">' + esc(st.placeholder) + "</span>";
      } else if (st.multi) {
        label.innerHTML = st.sel.map(function (s) {
          return '<span class="chip">' + esc(s.nombre) + (s.nueva ? " <i>(nueva)</i>" : "") +
            '<button type="button" class="chip-x" data-x="' + esc(s.id) + '">✕</button></span>';
        }).join("");
      } else {
        label.textContent = st.sel[0].nombre + (st.sel[0].nueva ? " (nueva)" : "");
      }
      el.dispatchEvent(new CustomEvent("combo-change", { bubbles: true }));
      if (!interno && st.submit) {
        var form = el.closest("form");
        if (form) form.submit();
      }
    }

    list.addEventListener("mousedown", function (ev) { ev.preventDefault(); }); // no perder el foco de la búsqueda
    list.addEventListener("click", function (ev) {
      var it = ev.target.closest(".combo-item");
      if (!it) return;
      if (it.classList.contains("combo-clear")) { st.sel = []; marcar(); cerrar(); return; }
      if (it.classList.contains("combo-new")) {
        var nombreNuevo = it.dataset.nueva;
        if (!st.sel.some(function (s) { return s.nueva && norm(s.nombre) === norm(nombreNuevo); })) {
          if (!st.multi) st.sel = [];
          st.sel.push({ id: "n:" + nombreNuevo, nombre: nombreNuevo, nueva: true });
        }
        marcar(); cerrar(); return;
      }
      var opt = st.opciones.find(function (o) { return String(o.id) === it.dataset.id; });
      if (!opt) return;
      if (st.multi) {
        var ix = st.sel.findIndex(function (s) { return !s.nueva && String(s.id) === String(opt.id); });
        if (ix >= 0) st.sel.splice(ix, 1);
        else st.sel.push({ id: opt.id, nombre: opt.nombre });
      } else {
        st.sel = [{ id: opt.id, nombre: opt.nombre }];
        cerrar();
      }
      marcar();
    });

    box.querySelector(".combo-label").addEventListener("click", function (ev) {
      var x = ev.target.closest(".chip-x");
      if (!x) return;
      ev.stopPropagation();
      st.sel = st.sel.filter(function (s) { return String(s.id) !== x.dataset.x; });
      marcar();
    });

    box.addEventListener("click", function () {
      panel.classList.contains("hidden") ? abrir() : cerrar();
    });
    search.addEventListener("input", renderList);
    search.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") { cerrar(); box.focus(); }
      if (ev.key === "Enter") {
        ev.preventDefault();
        var first = list.querySelector(".combo-item:not(.combo-clear)");
        if (first) first.click();
      }
    });
    document.addEventListener("click", function (ev) {
      if (!el.contains(ev.target)) cerrar();
    });

    marcar(true); // estado inicial sin autocommit del form
    return st;
  }

  function stName(el) {
    // "categoria_id" -> "categoria", "sabor_ids" -> "sabor"
    return (el.dataset.name || "").replace(/_ids?$/, "");
  }

  window.Combo = {
    init: init,
    initAll: function (root) {
      (root || document).querySelectorAll(".combo").forEach(function (el) { init(el); });
    },
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () { window.Combo.initAll(); });
  } else {
    window.Combo.initAll();
  }
})();
