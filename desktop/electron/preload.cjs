const { contextBridge, ipcRenderer } = require("electron");

// The page may ask the main process to open one stored artifact by id; main checks the sender and id.
contextBridge.exposeInMainWorld("aevraDesktop", Object.freeze({
  product: "Aevra",
  version: "0.1.0",
  openArtifact: (id) => ipcRenderer.invoke("aevra:open-artifact", String(id)),
}));
