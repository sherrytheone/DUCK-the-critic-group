const UI_WIDTH = 375;
const MAX_UI_HEIGHT = 720;

figma.showUI(__html__, { width: UI_WIDTH, height: 560, themeColors: true });

const REVIEWABLE_TYPES = new Set(["FRAME", "COMPONENT", "INSTANCE", "SECTION"]);
const MAX_SELECTION_COUNT = 3;
const MAX_EXPORT_WIDTH = 900;
const MAX_EXPORT_HEIGHT = 1600;

function getSelectionSummary() {
  const selection = [...figma.currentPage.selection];
  if (selection.length === 0) {
    return { ok: false, count: 0, message: "请在画布中选择 Frame 或组件" };
  }
  if (selection.length > MAX_SELECTION_COUNT) {
    return { ok: false, count: selection.length, message: "最多选择三个frame" };
  }
  if (selection.some(node => !REVIEWABLE_TYPES.has(node.type) || typeof node.exportAsync !== "function")) {
    return { ok: false, count: selection.length, message: "请只选择 Frame 或组件" };
  }
  const nodes = selection.map(node => ({
    id: node.id,
    name: node.name,
    type: node.type,
    width: node.width,
    height: node.height
  }));
  return {
    ok: true,
    count: nodes.length,
    mode: nodes.length >= 2 ? "compare" : "single",
    nodes,
    id: nodes[0].id,
    name: nodes[0].name,
    type: nodes[0].type
  };
}

async function exportNode(node) {
  const width = Math.max(1, node.width || MAX_EXPORT_WIDTH);
  const height = Math.max(1, node.height || MAX_EXPORT_HEIGHT);
  const scale = Math.min(1, MAX_EXPORT_WIDTH / width, MAX_EXPORT_HEIGHT / height);
  const bytes = await node.exportAsync({
    format: "PNG",
    constraint: { type: "SCALE", value: scale }
  });
  return { nodeId: node.id, name: node.name, width, height, bytes };
}

figma.ui.postMessage({ type: "SELECTION_CHANGED", selection: getSelectionSummary() });

figma.on("selectionchange", () => {
  figma.ui.postMessage({ type: "SELECTION_CHANGED", selection: getSelectionSummary() });
});

figma.ui.onmessage = async (message) => {
  if (message.type === "UI_READY") {
    figma.ui.postMessage({ type: "SELECTION_CHANGED", selection: getSelectionSummary() });
    return;
  }

  if (message.type === "UI_RESIZE") {
    const height = Math.min(MAX_UI_HEIGHT, Math.max(1, Math.ceil(Number(message.height) || 1)));
    figma.ui.resize(UI_WIDTH, height);
    return;
  }

  if (message.type === "EXPORT_SELECTION") {
    const requestId = message.requestId;
    const node = figma.currentPage.selection[0];
    if (!node || !REVIEWABLE_TYPES.has(node.type) || typeof node.exportAsync !== "function") {
      figma.ui.postMessage({
        type: "EXPORT_ERROR",
        requestId,
        message: "请先选择一个 Frame 或组件，再开始评审"
      });
      return;
    }

    try {
      const exported = await exportNode(node);
      figma.ui.postMessage({
        type: "EXPORT_DONE",
        requestId,
        ...exported
      });
    } catch (error) {
      figma.ui.postMessage({
        type: "EXPORT_ERROR",
        requestId,
        message: error && error.message ? error.message : String(error)
      });
    }
  }

  if (message.type === "EXPORT_COMPARISON") {
    const requestId = message.requestId;
    const nodes = [...figma.currentPage.selection];
    if (nodes.length < 2 || nodes.length > MAX_SELECTION_COUNT || nodes.some(node => !REVIEWABLE_TYPES.has(node.type) || typeof node.exportAsync !== "function")) {
      figma.ui.postMessage({
        type: "COMPARISON_EXPORT_ERROR",
        requestId,
        message: `请同时选择 2–${MAX_SELECTION_COUNT} 个 Frame 或组件`
      });
      return;
    }

    try {
      const candidates = await Promise.all(nodes.map(exportNode));
      figma.ui.postMessage({
        type: "COMPARISON_EXPORT_DONE",
        requestId,
        candidates
      });
    } catch (error) {
      figma.ui.postMessage({
        type: "COMPARISON_EXPORT_ERROR",
        requestId,
        message: error && error.message ? error.message : String(error)
      });
    }
  }

  if (message.type === "NOTIFY") {
    figma.notify(message.message);
  }
};
