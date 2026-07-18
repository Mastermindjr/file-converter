import type { FileFormat, FileData, FormatHandler, ConvertPathNode } from "./FormatHandler.js";
import normalizeMimeType from "./normalizeMimeType.js";
import handlers from "./handlers";
import { TraversionGraph } from "./TraversionGraph.js";
import { BadMagicError, EOFError, InitializationError } from "src/errors.ts";

/** Files currently selected for conversion */
let selectedFiles: File[] = [];
/**
 * Whether to use "simple" mode.
 * - In **simple** mode, the input/output lists are grouped by file format.
 * - In **advanced** mode, these lists are grouped by format handlers, which
 *   requires the user to manually select the tool that processes the output.
 */
let simpleMode: boolean = true;

const ui = {
  fileInput: document.querySelector("#file-input") as HTMLInputElement,
  fileSelectArea: document.querySelector("#file-area") as HTMLDivElement,
  convertButton: document.querySelector("#convert-button") as HTMLButtonElement,
  modeToggleButton: document.querySelector("#mode-button") as HTMLButtonElement,
  inputList: document.querySelector("#from-list") as HTMLDivElement,
  outputList: document.querySelector("#to-list") as HTMLDivElement,
  inputSearch: document.querySelector("#search-from") as HTMLInputElement,
  outputSearch: document.querySelector("#search-to") as HTMLInputElement,
  popupBox: document.querySelector("#popup") as HTMLDivElement,
  popupBackground: document.querySelector("#popup-bg") as HTMLDivElement
};

/**
 * Filters a list of butttons to exclude those not matching a substring.
 * @param list Button list (div) to filter.
 * @param string Substring for which to search.
 */
const filterButtonList = (list: HTMLDivElement, string: string) => {
  // Sin texto de búsqueda mandan los grupos (colapsados/expandidos/ver más).
  if (!string.trim()) {
    applyGroupVisibility(list);
    return;
  }
  for (const button of Array.from(list.children)) {
    if (!(button instanceof HTMLButtonElement)) continue;
    if (button.classList.contains("show-more")) {
      button.style.display = "none";      // buscando se muestran todos
      continue;
    }
    const formatIndex = button.getAttribute("format-index");
    let hasExtension = false;
    if (formatIndex) {
      const format = allOptions[parseInt(formatIndex)];
      hasExtension = format?.format.extension.toLowerCase().includes(string);
    }
    const hasText = button.textContent.toLowerCase().includes(string);
    if (!hasExtension && !hasText) {
      button.style.display = "none";
    } else {
      button.style.display = "";
    }
  }
  // Ocultar las cabeceras de grupo que se quedan sin resultados visibles.
  let header: HTMLElement | null = null;
  let groupHasVisible = false;
  for (const child of Array.from(list.children)) {
    if (child instanceof HTMLElement && child.classList.contains("group-header")) {
      if (header) header.style.display = groupHasVisible ? "" : "none";
      header = child;
      groupHasVisible = false;
    } else if (child instanceof HTMLButtonElement && child.style.display !== "none") {
      groupHasVisible = true;
    }
  }
  if (header) header.style.display = groupHasVisible ? "" : "none";
}

/**
 * Handles search box input by filtering its parent container.
 * @param event Input event from an {@link HTMLInputElement}
 */
const searchHandler = (event: Event) => {
  const target = event.target;
  if (!(target instanceof HTMLInputElement)) return;

  const targetParentList = target.parentElement?.querySelector(".format-list");
  if (!(targetParentList instanceof HTMLDivElement)) return;

  const string = target.value.toLowerCase();
  filterButtonList(targetParentList, string);
};

// Assign search handler to both search boxes
ui.inputSearch.oninput = searchHandler;
ui.outputSearch.oninput = searchHandler;

// Map clicks in the file selection area to the file input element
ui.fileSelectArea.onclick = () => {
  ui.fileInput.click();
};

/**
 * Validates and stores the given files as the conversion input, and
 * auto-selects the matching input format. Used by the file picker,
 * drag-and-drop, clipboard paste, and the local service's file bridge
 * (`?load=<name>` preloading).
 */
const loadFiles = (files: File[]) => {

  if (files.length === 0) return;

  if (files.some(c => c.type !== files[0].type)) {
    return alert("Todos los ficheros de entrada deben ser del mismo tipo.");
  }
  files.sort((a, b) => a.name === b.name ? 0 : (a.name < b.name ? -1 : 1));
  selectedFiles = files;

  ui.fileSelectArea.innerHTML = `<h2>
    ${files[0].name}
    ${files.length > 1 ? `<br>… y ${files.length - 1} más` : ""}
  </h2>`;

  // Common MIME type adjustments (to match "mime" library)
  let mimeType = normalizeMimeType(files[0].type);

  const fileExtension = files[0].name.split(".").pop()?.toLowerCase();

  // Find all buttons matching the input MIME type.
  const buttonsMatchingMime = Array.from(ui.inputList.children).filter(button => {
    if (!(button instanceof HTMLButtonElement)) return false;
    return button.getAttribute("mime-type") === mimeType;
  }) as HTMLButtonElement[];
  // If there are multiple, find one with a matching extension too
  let inputFormatButton: HTMLButtonElement;
  if (buttonsMatchingMime.length > 1) {
    inputFormatButton = buttonsMatchingMime.find(button => {
      const formatIndex = button.getAttribute("format-index");
      if (!formatIndex) return;
      const format = allOptions[parseInt(formatIndex)];
      return format.format.extension === fileExtension;
    }) || buttonsMatchingMime[0];
  } else {
    inputFormatButton = buttonsMatchingMime[0];
  }
  // Click button with matching MIME type.
  if (mimeType && inputFormatButton instanceof HTMLButtonElement) {
    inputFormatButton.click();
    ui.inputSearch.value = mimeType;
    filterButtonList(ui.inputList, ui.inputSearch.value);
    return;
  }

  // Fall back to matching format by file extension if MIME type wasn't found.
  const buttonExtension = Array.from(ui.inputList.children).find(button => {
    if (!(button instanceof HTMLButtonElement)) return false;
    const formatIndex = button.getAttribute("format-index");
    if (!formatIndex) return;
    const format = allOptions[parseInt(formatIndex)];
    return format.format.extension.toLowerCase() === fileExtension;
  });
  if (buttonExtension instanceof HTMLButtonElement) {
    buttonExtension.click();
    ui.inputSearch.value = buttonExtension.getAttribute("mime-type") || "";
  } else {
    ui.inputSearch.value = fileExtension || "";
  }

  filterButtonList(ui.inputList, ui.inputSearch.value);

};

/**
 * Validates and stores user selected files. Works for both manual
 * selection and file drag-and-drop.
 * @param event Either a file input element's "change" event,
 * or a "drop" event.
 */
const fileSelectHandler = (event: Event) => {

  let inputFiles;

  if (event instanceof DragEvent) {
    inputFiles = event.dataTransfer?.files;
    if (inputFiles) event.preventDefault();
  } else if (event instanceof ClipboardEvent) {
    inputFiles = event.clipboardData?.files;
  } else {
    const target = event.target;
    if (!(target instanceof HTMLInputElement)) return;
    inputFiles = target.files;
  }

  if (!inputFiles) return;
  loadFiles(Array.from(inputFiles));

};

// Files requested through the local service's file bridge
// (/convert/?load=<name>): preloaded after the format list is ready,
// and converted outputs are saved back to the bridge.
const bridgeLoadNames = new URLSearchParams(location.search).getAll("load");

/** Fetches the bridge files named in `?load=` and loads them as input. */
async function loadFromBridge () {
  if (bridgeLoadNames.length === 0) return;
  try {
    const files: File[] = [];
    for (const name of bridgeLoadNames) {
      const resp = await fetch("/files/" + encodeURIComponent(name));
      if (!resp.ok) throw new Error(`HTTP ${resp.status} al pedir "${name}"`);
      files.push(new File([await resp.blob()], name));
    }
    loadFiles(files);
  } catch (e) {
    alert("No se pudo cargar el fichero del puente:\n" + e);
  }
}

/** Uploads a converted output back to the file bridge. Returns success. */
async function saveToBridge (bytes: Uint8Array, name: string) {
  try {
    const resp = await fetch("/api/upload?name=" + encodeURIComponent(name), {
      method: "POST",
      body: new Blob([bytes as BlobPart]),
    });
    return resp.ok;
  } catch {
    return false;
  }
}

// Add the file selection handler to both the file input element and to
// the window as a drag-and-drop event, and to the clipboard paste event.
ui.fileInput.addEventListener("change", fileSelectHandler);
window.addEventListener("drop", fileSelectHandler);
window.addEventListener("dragover", e => e.preventDefault());
window.addEventListener("paste", fileSelectHandler);

/**
 * Display an on-screen popup.
 * @param html HTML content of the popup box.
 */
window.showPopup = function (html: string) {
  ui.popupBox.innerHTML = html;
  ui.popupBox.style.display = "block";
  ui.popupBackground.style.display = "block";
}
/**
 * Hide the on-screen popup.
 */
window.hidePopup = function () {
  ui.popupBox.style.display = "none";
  ui.popupBackground.style.display = "none";
}

/**
 * Ventana de progreso: título, detalle y barra con porcentaje.
 * @param percent 0-100, o null para la animación indeterminada.
 */
function showProgressPopup (title: string, detail: string, percent: number | null) {
  const pct = percent === null ? null : Math.max(0, Math.min(100, percent));
  window.showPopup(
    `<h2>${title}</h2>
    <p>${detail}</p>
    <div class="progress-track${pct === null ? " indet" : ""}"><i style="width:${pct === null ? 30 : pct}%"></i></div>
    <p class="progress-pct">${pct === null ? "&nbsp;" : pct.toFixed(0) + " %"}</p>`
  );
}

const allOptions: Array<{ format: FileFormat, handler: FormatHandler }> = [];

window.supportedFormatCache = new Map();
window.traversionGraph = new TraversionGraph();

window.printSupportedFormatCache = () => {
  const entries = [];
  for (const entry of window.supportedFormatCache) {
    entries.push(entry);
  }
  return JSON.stringify(entries, null, 2);
}


// ── Agrupación de formatos por tipo (Vídeo, Audio, Imagen…) ────────────────
// El grupo sale de `format.category` y, si falta, del tipo MIME principal.

const GROUP_ORDER = [
  "video", "audio", "image", "vector", "document", "text", "spreadsheet",
  "presentation", "font", "archive", "data", "code", "database", "model",
  "application", "other",
];
const GROUP_LABELS: Record<string, string> = {
  video: "Vídeo", audio: "Audio", image: "Imagen", vector: "Imagen vectorial",
  document: "Documento", text: "Texto", spreadsheet: "Hoja de cálculo",
  presentation: "Presentación", font: "Tipografía",
  archive: "Comprimidos y paquetes", data: "Datos", code: "Código",
  database: "Base de datos", model: "Modelos 3D", application: "Aplicación",
  other: "Otros",
};

function groupOfFormat (format: FileFormat): string {
  let category = format.category;
  if (Array.isArray(category)) category = category[0];
  if (category && GROUP_ORDER.includes(category)) return category;
  const major = (format.mime || "").split("/")[0];
  if (GROUP_ORDER.includes(major)) return major;
  return "other";
}

// Formatos "de andar por casa" de cada grupo: al expandir un grupo se muestran
// estos primero y el resto queda tras el botón "Ver N formatos más…".
const COMMON_FORMATS: Record<string, string[]> = {
  video: ["mp4", "mkv", "webm", "avi", "mov", "gif"],
  audio: ["mp3", "wav", "flac", "m4a", "aac", "ogg", "opus"],
  image: ["png", "jpg", "webp", "bmp", "gif", "ico"],
  document: ["pdf", "docx", "txt", "epub", "html"],
};

type GroupEntry = { button: HTMLButtonElement, format: FileFormat };

function pushToGroup (
  groups: Map<string, GroupEntry[]>,
  format: FileFormat,
  button: HTMLButtonElement,
) {
  const key = groupOfFormat(format);
  let bucket = groups.get(key);
  if (!bucket) {
    bucket = [];
    groups.set(key, bucket);
  }
  bucket.push({ button, format });
}

/**
 * Aplica la visibilidad según el estado de cada grupo (sin filtro de búsqueda):
 * colapsado -> nada; expandido -> comunes + "ver más"; con "ver más" pulsado
 * (clase show-all en la cabecera) -> todo.
 */
function applyGroupVisibility (list: HTMLDivElement) {
  let header: HTMLElement | null = null;
  for (const child of Array.from(list.children)) {
    if (!(child instanceof HTMLElement)) continue;
    if (child.classList.contains("group-header")) {
      header = child;
      header.style.display = "";
      continue;
    }
    if (!header) continue;
    const collapsed = header.classList.contains("collapsed");
    const showAll = header.classList.contains("show-all");
    if (child.classList.contains("show-more")) {
      child.style.display = (collapsed || showAll) ? "none" : "";
    } else if (child.classList.contains("fmt-extra")) {
      child.style.display = (!collapsed && showAll) ? "" : "none";
    } else {
      child.style.display = collapsed ? "none" : "";
    }
  }
}

/**
 * Vuelca los botones en la lista agrupados por tipo: cabecera plegable por
 * grupo (colapsado por defecto), formatos comunes primero y el resto en orden
 * alfabético tras un "Ver N formatos más…".
 */
function renderGroupedList (list: HTMLDivElement, groups: Map<string, GroupEntry[]>) {
  list.innerHTML = "";
  for (const key of GROUP_ORDER) {
    const items = groups.get(key);
    if (!items || items.length === 0) continue;
    items.sort((a, b) =>
      (a.button.textContent || "").localeCompare(b.button.textContent || ""));

    // Separar comunes (en el orden de COMMON_FORMATS) del resto.
    const commons = COMMON_FORMATS[key] || [];
    const indexOfCommon = (format: FileFormat) => {
      const ext = (format.extension || format.format || "").toLowerCase();
      return commons.indexOf(ext === "jpeg" ? "jpg" : ext);
    };
    const common = items.filter(it => indexOfCommon(it.format) >= 0)
      .sort((a, b) => indexOfCommon(a.format) - indexOfCommon(b.format));
    const extra = common.length ? items.filter(it => indexOfCommon(it.format) < 0) : [];
    const plain = common.length ? [] : items;

    const header = document.createElement("div");
    header.className = "group-header collapsed";
    header.innerHTML = `<span class="chev">▸</span> ` +
      `${GROUP_LABELS[key] || key} <span class="count">(${items.length})</span>`;
    header.onclick = () => {
      header.classList.toggle("collapsed");
      applyGroupVisibility(list);
    };
    list.appendChild(header);

    for (const it of common) list.appendChild(it.button);
    for (const it of plain) list.appendChild(it.button);
    if (extra.length) {
      const more = document.createElement("button");
      more.type = "button";
      more.className = "show-more";
      more.textContent = `Ver ${extra.length} formatos más…`;
      more.onclick = () => {
        header.classList.add("show-all");
        applyGroupVisibility(list);
      };
      list.appendChild(more);
      for (const it of extra) {
        it.button.classList.add("fmt-extra");
        list.appendChild(it.button);
      }
    }
  }
  applyGroupVisibility(list);
}

async function buildOptionList () {

  allOptions.length = 0;
  ui.inputList.innerHTML = "";
  ui.outputList.innerHTML = "";
  const seenInputs = new Set<string>();
  const seenOutputs = new Set<string>();
  const inputGroups = new Map<string, GroupEntry[]>();
  const outputGroups = new Map<string, GroupEntry[]>();

  for (const handler of handlers) {
    if (!window.supportedFormatCache.has(handler.name)) {
      console.warn(`Cache miss for formats of handler "${handler.name}".`);
      try {
        await handler.init();
      } catch (err) {console.warn(`Handler "${handler.name}" threw an error while initializing: ${(err as Error).message}`); continue; }
      if (handler.supportedFormats) {
        window.supportedFormatCache.set(handler.name, handler.supportedFormats);
        console.info(`Updated supported format cache for "${handler.name}".`);
      }
    }
    const supportedFormats = window.supportedFormatCache.get(handler.name);
    if (!supportedFormats) {
      console.warn(`Handler "${handler.name}" doesn't support any formats.`);
      continue;
    }
    for (const format of supportedFormats) {

      if (!format.mime) continue;

      allOptions.push({ format, handler });

      // In simple mode, display each input/output format only once
      let addToInputs = true, addToOutputs = true;
      if (simpleMode) {
        const key = `${format.mime}|${format.format}`;
        addToInputs = !seenInputs.has(key);
        addToOutputs = !seenOutputs.has(key);
        if ((!format.from || !addToInputs) && (!format.to || !addToOutputs)) continue;
      }

      const newOption = document.createElement("button");
      newOption.setAttribute("format-index", (allOptions.length - 1).toString());
      newOption.setAttribute("mime-type", format.mime);

      const formatDescriptor = format.format.toUpperCase();
      if (simpleMode) {
        // Hide any handler-specific information in simple mode
        const cleanName = format.name
          .split("(").join(")").split(")")
          .filter((_, i) => i % 2 === 0)
          .filter(c => c != "")
          .join(" ");
        newOption.appendChild(document.createTextNode(`${formatDescriptor} - ${cleanName} (${format.mime})`));
      } else {
        newOption.appendChild(document.createTextNode(`${formatDescriptor} - ${format.name} (${format.mime}) ${handler.name}`));
      }

      const clickHandler = (event: Event) => {
        if (!(event.target instanceof HTMLButtonElement)) return;
        const targetParent = event.target.parentElement;
        const previous = targetParent?.getElementsByClassName("selected")?.[0];
        if (previous) previous.className = "";
        event.target.className = "selected";
        const allSelected = document.getElementsByClassName("selected");
        if (allSelected.length === 2) {
          ui.convertButton.className = "";
        } else {
          ui.convertButton.className = "disabled";
        }
      };

      if (format.from && addToInputs) {
        const clone = newOption.cloneNode(true) as HTMLButtonElement;
        clone.onclick = clickHandler;
        pushToGroup(inputGroups, format, clone);
        seenInputs.add(`${format.mime}|${format.format}`);
      }
      if (format.to && addToOutputs) {
        const clone = newOption.cloneNode(true) as HTMLButtonElement;
        clone.onclick = clickHandler;
        pushToGroup(outputGroups, format, clone);
        seenOutputs.add(`${format.mime}|${format.format}`);
      }

    }
  }
  renderGroupedList(ui.inputList, inputGroups);
  renderGroupedList(ui.outputList, outputGroups);
  window.traversionGraph.init(window.supportedFormatCache, handlers);
  filterButtonList(ui.inputList, ui.inputSearch.value);
  filterButtonList(ui.outputList, ui.outputSearch.value);

  window.hidePopup();

}

(async () => {
  try {
    const cacheJSON = await fetch("cache.json").then(r => r.json());
    window.supportedFormatCache = new Map(cacheJSON);
  } catch {
    console.warn(
      "Missing supported format precache.\n\n" +
      "Consider saving the output of printSupportedFormatCache() to cache.json."
    );
  } finally {
    await buildOptionList();
    console.log("Built initial format list.");
    await loadFromBridge();
  }
})();

ui.modeToggleButton.addEventListener("click", () => {
  simpleMode = !simpleMode;
  if (simpleMode) {
    ui.modeToggleButton.textContent = "Modo avanzado";
    document.body.style.setProperty("--highlight-color", "#6366f1");
  } else {
    ui.modeToggleButton.textContent = "Modo simple";
    document.body.style.setProperty("--highlight-color", "#FF6F1C");
  }
  buildOptionList();
});

let deadEndAttempts: ConvertPathNode[][];

async function attemptConvertPath (files: FileData[], path: ConvertPathNode[]) {

  const pathString = path.map(c => c.format.format).join(" → ");

  // Exit early if we've encountered a known dead end
  for (const deadEnd of deadEndAttempts) {
    let isDeadEnd = true;
    for (let i = 0; i < deadEnd.length; i++) {
      if (path[i] === deadEnd[i]) continue;
      isDeadEnd = false;
      break;
    }
    if (isDeadEnd) {
      const deadEndString = deadEnd.slice(-2).map(c => c.format.format).join(" → ");
      console.warn(`Skipping ${pathString} due to dead end near ${deadEndString}.`);
      return null;
    }
  }

  const totalSteps = path.length - 1;
  for (let i = 0; i < totalSteps; i ++) {
    const stepLabel = `Paso ${i + 1} de ${totalSteps}: ` +
      `<b>${path[i].format.format} → ${path[i + 1].format.format}</b><br>` +
      `<small>Ruta: ${pathString}</small>`;
    showProgressPopup("Convirtiendo…", stepLabel, (i / totalSteps) * 100);
    // Si el motor del paso informa de su avance (ffmpeg), se interpola dentro
    // del tramo que le corresponde a este paso.
    window.onEngineProgress = (frac) => {
      const clamped = Math.max(0, Math.min(1, frac));
      showProgressPopup("Convirtiendo…", stepLabel, ((i + clamped) / totalSteps) * 100);
    };
    const handler = path[i + 1].handler;
    try {
      let supportedFormats = window.supportedFormatCache.get(handler.name);
      if (!handler.ready) {
        await handler.init();
        if (!handler.ready) throw new InitializationError(`Handler "${handler.name}" not ready after init.`);
        if (handler.supportedFormats) {
          window.supportedFormatCache.set(handler.name, handler.supportedFormats);
          supportedFormats = handler.supportedFormats;
        }
      }
      if (!supportedFormats) throw new TypeError(`Handler "${handler.name}" doesn't support any formats.`);
      const inputFormat = supportedFormats.find(c =>
        c.from
        && c.mime === path[i].format.mime
        && c.format === path[i].format.format
      ) || (handler.supportAnyInput ? path[i].format : undefined);
      if (!inputFormat) throw new TypeError(`Handler "${handler.name}" doesn't support the "${path[i].format.format}" format.`);
      files = (await Promise.all([
        handler.doConvert(files, inputFormat, path[i + 1].format),
        // Ensure that we wait long enough for the UI to update
        new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      ]))[0];
      if (files.some(c => !c.bytes.length)) throw new RangeError("Output is empty.");
    } catch (e) {

      console.log(path.map(c => c.format.format));
      console.error(handler.name, `${path[i].format.format} → ${path[i + 1].format.format}`, e);

      // Dead ends are added both to the graph and to the attempt system.
      // The graph may still have old paths queued from before they were
      // marked as dead ends, so we catch that here.
      const deadEndPath = path.slice(0, i + 2);
      deadEndAttempts.push(deadEndPath);
      window.traversionGraph.addDeadEndPath(path.slice(0, i + 2));

      window.onEngineProgress = undefined;
      showProgressPopup("Buscando ruta de conversión…",
        "Esa ruta no funcionó; probando otra…", null);
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));

      return null;

    }
  }

  window.onEngineProgress = undefined;
  return { files, path };

}

window.tryConvertByTraversing = async function (
  files: FileData[],
  from: ConvertPathNode,
  to: ConvertPathNode
) {
  deadEndAttempts = [];
  window.traversionGraph.clearDeadEndPaths();
  for await (const path of window.traversionGraph.searchPath(from, to, simpleMode)) {
    // Use exact output format if the target handler supports it
    if (path.at(-1)?.handler === to.handler) {
      path[path.length - 1] = to;
    }
    const attempt = await attemptConvertPath(files, path);
    if (attempt) return attempt;
  }
  return null;
}

function downloadFile (bytes: Uint8Array, name: string) {
  const blob = new Blob([bytes as BlobPart], { type: "application/octet-stream" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = name;
  link.click();
}

ui.convertButton.onclick = async function () {

  const inputFiles = selectedFiles;

  if (inputFiles.length === 0) {
    return alert("Elige un fichero de entrada.");
  }

  const inputButton = document.querySelector("#from-list .selected");
  if (!inputButton) return alert("Indica el formato de entrada.");

  const outputButton = document.querySelector("#to-list .selected");
  if (!outputButton) return alert("Indica el formato de salida.");

  const inputOption = allOptions[Number(inputButton.getAttribute("format-index"))];
  const outputOption = allOptions[Number(outputButton.getAttribute("format-index"))];

  const inputFormat = inputOption.format;
  const outputFormat = outputOption.format;

  try {

    const inputFileData = [];
    for (const inputFile of inputFiles) {
      const inputBuffer = await inputFile.arrayBuffer();
      const inputBytes = new Uint8Array(inputBuffer);
      if (
        inputFormat.mime === outputFormat.mime
        && inputFormat.format === outputFormat.format
      ) {
        downloadFile(inputBytes, inputFile.name);
        continue;
      }
      inputFileData.push({ name: inputFile.name, bytes: inputBytes });
    }

    showProgressPopup("Buscando ruta de conversión…",
      "Analizando conversiones posibles…", null);
    // Delay for a bit to give the browser time to render
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));

    const output = await window.tryConvertByTraversing(inputFileData, inputOption, outputOption);
    if (!output) {
      window.hidePopup();
      alert("No se encontró una ruta de conversión.");
      return;
    }

    // If the input came from the file bridge, save the outputs back to it
    // too, so the result can be picked up from any device on the network.
    let bridgeSaved = 0;
    for (const file of output.files) {
      downloadFile(file.bytes, file.name);
      if (bridgeLoadNames.length > 0 && await saveToBridge(file.bytes, file.name)) {
        bridgeSaved++;
      }
    }

    window.showPopup(
      `<h2>¡Convertido de ${inputOption.format.format} a ${outputOption.format.format}!</h2>` +
      `<p>Ruta usada: <b>${output.path.map(c => c.format.format).join(" → ")}</b>.</p>\n` +
      (bridgeSaved > 0
        ? `<p>El resultado también se ha guardado en el <a href="/">puente de ficheros</a>.</p>\n`
        : "") +
      `<button onclick="window.hidePopup()">OK</button>`
    );

  } catch (e) {

    window.hidePopup();
    alert("Error inesperado durante la conversión:\n" + e);
    console.error(e);

  }

};

// Display the current git commit SHA in the UI, if available
{
  const commitElement = document.querySelector("#commit-id");
  if (commitElement) {
    commitElement.textContent = import.meta.env.VITE_COMMIT_SHA ?? "unknown";
  }
}
