"use strict";

const ROW_HEIGHT = 34;
const FRAGMENT_WINDOW = 200;
const HEX_LENGTH = 256;
const DEFAULT_HEX_PANE_HEIGHT = 260;
const HEX_PANE_STORAGE_KEY = "pg_walviz.hexPaneHeight";
const DEFAULT_SIDE_PANE_WIDTHS = { left: 258, right: 340 };
const SIDE_PANE_STORAGE_KEYS = {
  left: "pg_walviz.leftPaneWidth",
  right: "pg_walviz.rightPaneWidth",
};
const $ = (selector) => document.querySelector(selector);

const state = {
  snapshot: null,
  selectedSegment: null,
  segmentPages: [],
  segmentFragments: [],
  segmentRegions: [],
  matchedFragments: [],
  filteredFragments: [],
  fragmentTotal: 0,
  fragmentOffset: 0,
  fragmentRequest: 0,
  loadedPageId: null,
  filterTimer: null,
  scrollTimer: null,
  selectedRecord: null,
  selectedFragment: null,
  selectedPage: null,
  selectedDetail: null,
  detailRequest: 0,
  hexRequest: 0,
  hexOffset: 0,
};

const rmgrColors = [
  "#117565", "#b14d4d", "#3977a8", "#9b6b20", "#6655a5", "#3d8b48",
  "#b65a8b", "#54717c", "#9b4d2f", "#287f91", "#746a2f", "#7b4a78",
];

const layoutColors = {
  "record-header": "#4b5563",
  "block-header": "#2563a6",
  "block-number": "#c05a32",
  "image-header": "#9a6b16",
  "main-data-header": "#7b4fa3",
  "relation-locator": "#27856f",
  "origin-header": "#9d466f",
  "toplevel-xid-header": "#665bb4",
  "full-page-image": "#169c93",
  "block-data": "#4389c7",
  "main-data": "#c04e8a",
  "record-data": "#b84b48",
  "alignment-padding": "#e2b42d",
};

Object.entries(layoutColors).forEach(([kind, color]) => {
  document.documentElement.style.setProperty(`--layout-${kind}`, color);
});

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text === null ? "" : String(text);
  return node;
}

function formatNumber(value) {
  return new Intl.NumberFormat().format(value || 0);
}

function formatBytes(value) {
  const units = ["B", "KiB", "MiB", "GiB"];
  let amount = Number(value || 0);
  let index = 0;
  while (amount >= 1024 && index < units.length - 1) {
    amount /= 1024;
    index += 1;
  }
  return `${amount.toFixed(index === 0 || amount >= 10 ? 0 : 1)} ${units[index]}`;
}

function hex(value, width = 0) {
  return `0x${Number(value).toString(16).padStart(width, "0")}`;
}

function addDetail(list, label, value) {
  list.append(element("dt", "", label), element("dd", "", value));
}

function renderHeader() {
  const summary = state.snapshot.summary;
  const values = [
    [formatNumber(summary.record_count), "records"],
    [formatBytes(summary.record_bytes), "record bytes"],
    [formatNumber(summary.full_page_images), "FPIs"],
  ];
  const container = $("#global-summary");
  values.forEach(([value, label]) => {
    const item = element("span", "summary-value");
    item.append(element("strong", "", value), element("span", "", label));
    container.append(item);
  });

  const decoder = state.snapshot.decoder;
  const status = $("#decoder-status");
  status.textContent = decoder.available ? decoder.version : "Physical decoder only";
  status.title = decoder.message || decoder.executable || "";
  status.classList.toggle("available", decoder.available);

  const select = $("#segment-select");
  state.snapshot.segments.forEach((segment) => {
    const option = element("option", "", `${segment.name} | ${formatBytes(segment.size)}`);
    option.value = String(segment.id);
    select.append(option);
  });
}

function renderSegmentDetails() {
  const segment = state.selectedSegment;
  $("#segment-name").textContent = segment.name;
  $("#segment-range").textContent =
    `${segment.base_lsn} to ${formatLsn(parseLsn(segment.base_lsn) + BigInt(segment.size))}`;
  $("#scale-start").textContent = segment.base_lsn;
  $("#scale-middle").textContent =
    formatLsn(parseLsn(segment.base_lsn) + BigInt(Math.floor(segment.size / 2)));
  $("#scale-end").textContent =
    formatLsn(parseLsn(segment.base_lsn) + BigInt(segment.size));

  const list = $("#segment-details");
  list.replaceChildren();
  addDetail(list, "WAL format", segment.format_version);
  addDetail(list, "Timeline", segment.timeline);
  addDetail(list, "System ID", segment.system_id);
  addDetail(list, "Page magic", segment.magic);
  addDetail(list, "WAL page", formatBytes(segment.block_size));
  addDetail(list, "File size", formatBytes(segment.size));
  addDetail(list, "Records", formatNumber(segment.record_count));
  addDetail(list, "Padding", formatBytes(segment.padding_bytes));
  addDetail(list, "Zero-fill", formatBytes(segment.zero_fill_bytes));
  addDetail(list, "Byte order", segment.byte_order);
  addDetail(list, "Partial", segment.partial ? "yes" : "no");
}

function parseLsn(value) {
  const [high, low] = value.split("/");
  return (BigInt(`0x${high}`) << 32n) + BigInt(`0x${low}`);
}

function formatLsn(value) {
  const lsn = typeof value === "bigint" ? value : BigInt(value);
  const high = lsn >> 32n;
  const low = lsn & 0xFFFFFFFFn;
  return `${high.toString(16).toUpperCase()}/${low.toString(16).toUpperCase().padStart(8, "0")}`;
}

function fragmentMatchesFilters(item, filters) {
  const { record, page } = item;
  if (filters.rmgr && record.rmgr !== filters.rmgr) return false;
  if (filters.fpi && !record.full_page_images) return false;
  if (filters.crc && record.crc_valid !== false) return false;
  if (!filters.search) return true;
  const text = [
    page.index,
    `#${record.id}`,
    record.lsn,
    record.rmgr,
    record.record_type || "",
    record.description || "",
    record.xid,
  ].join(" ").toLowerCase();
  return text.includes(filters.search);
}

function currentFilters() {
  return {
    search: $("#record-search").value.trim().toLowerCase(),
    rmgr: $("#rmgr-filter").value,
    fpi: $("#fpi-filter").checked,
    crc: $("#crc-filter").checked,
  };
}

function sameFragment(left, right) {
  return Boolean(left && right)
    && left.segment_id === right.segment_id
    && left.file_offset === right.file_offset
    && left.size === right.size;
}

function normalizeFragmentItem(item, listIndex) {
  const fragment = item.record.fragments.find(
    (candidate) => sameFragment(candidate, item.fragment)
  ) || item.fragment;
  return {
    record: item.record,
    fragment,
    page: state.segmentPages[item.page_index],
    listIndex,
  };
}

function fragmentQuery(offset, limit, includePage = true) {
  const filters = currentFilters();
  const query = new URLSearchParams({
    offset: String(offset),
    limit: String(limit),
  });
  if (includePage && state.selectedPage) {
    query.set("page", String(state.selectedPage.index));
  }
  if (filters.search) query.set("search", filters.search);
  if (filters.rmgr) query.set("rmgr", filters.rmgr);
  if (filters.fpi) query.set("fpi", "1");
  if (filters.crc) query.set("crc", "1");
  return `/api/segment/${state.selectedSegment.id}/fragments?${query}`;
}

async function fetchFragmentWindow(offset, resetScroll = false) {
  const request = ++state.fragmentRequest;
  const response = await fetch(
    fragmentQuery(offset, FRAGMENT_WINDOW, false),
    { cache: "no-store" }
  );
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const result = await response.json();
  if (request !== state.fragmentRequest || state.selectedPage) return;
  state.fragmentTotal = result.total;
  state.fragmentOffset = result.offset;
  state.filteredFragments = result.items.map(
    (item, index) => normalizeFragmentItem(item, result.offset + index)
  );
  state.matchedFragments = state.filteredFragments;
  $("#record-count").textContent =
    `${formatNumber(result.total)} matching fragments`;
  $("#record-spacer").style.height = `${result.total * ROW_HEIGHT}px`;
  if (resetScroll) $("#record-viewport").scrollTop = 0;
  renderVirtualRows();
  updateFragmentNavigation();
}

async function loadPageFragments(page) {
  const request = ++state.fragmentRequest;
  const query = new URLSearchParams({
    page: String(page.index),
    offset: "0",
    limit: "1000",
  });
  const response = await fetch(
    `/api/segment/${state.selectedSegment.id}/fragments?${query}`,
    { cache: "no-store" }
  );
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const result = await response.json();
  if (request !== state.fragmentRequest || state.selectedPage?.id !== page.id) {
    return false;
  }
  state.segmentFragments = result.items.map(
    (item, index) => normalizeFragmentItem(item, index)
  ).sort(
    (left, right) => left.fragment.file_offset - right.fragment.file_offset
      || left.record.id - right.record.id
  );
  state.loadedPageId = page.id;
  return true;
}

function updateFragmentNavigation() {
  if (!state.selectedSegment) return;
  const selected = state.filteredFragments.find(
    (item) => sameFragment(item.fragment, state.selectedFragment)
  );
  const index = selected?.listIndex;
  $("#fragment-prev").disabled = !Number.isInteger(index) || index <= 0;
  $("#fragment-next").disabled =
    !Number.isInteger(index) || index >= state.fragmentTotal - 1;
}

async function navigateFragment(direction) {
  const selected = state.filteredFragments.find(
    (item) => sameFragment(item.fragment, state.selectedFragment)
  );
  if (!selected) return;
  const targetIndex = selected.listIndex + direction;
  if (targetIndex < 0 || targetIndex >= state.fragmentTotal) return;
  let target = state.filteredFragments.find(
    (item) => item.listIndex === targetIndex
  );
  if (!target && !state.selectedPage) {
    const response = await fetch(
      fragmentQuery(targetIndex, 1, false),
      { cache: "no-store" }
    );
    if (!response.ok) return;
    const result = await response.json();
    if (result.items.length) {
      target = normalizeFragmentItem(result.items[0], targetIndex);
    }
  }
  if (!target) return;
  await selectPhysicalOffset(
    target.fragment.file_offset,
    { reveal: true }
  );
}

async function applyFilters(resetScroll = true) {
  if (!state.selectedPage) {
    state.segmentFragments = [];
    $("#clear-page-filter").hidden = true;
    await fetchFragmentWindow(0, resetScroll);
    updateOverviewStatus();
    return;
  }
  const filters = currentFilters();
  const scopedFragments = state.segmentFragments;
  state.matchedFragments = state.segmentFragments.filter(
    (item) => fragmentMatchesFilters(item, filters)
  );
  state.filteredFragments = state.matchedFragments.map(
    (item, index) => ({ ...item, listIndex: index })
  );
  state.fragmentTotal = state.filteredFragments.length;
  state.fragmentOffset = 0;
  $("#record-count").textContent = `${
    formatNumber(state.filteredFragments.length)
  } of ${formatNumber(scopedFragments.length)} fragments on page ${
    state.selectedPage.index
  }`;
  $("#clear-page-filter").hidden = false;
  $("#record-spacer").style.height =
    `${state.filteredFragments.length * ROW_HEIGHT}px`;
  if (resetScroll) $("#record-viewport").scrollTop = 0;
  updateOverviewStatus();
  renderVirtualRows();
  updateFragmentNavigation();
}

function renderVirtualRows() {
  const rows = $("#record-rows");
  rows.replaceChildren();
  for (const item of state.filteredFragments) {
    const { record, fragment, page } = item;
    const selected = sameFragment(fragment, state.selectedFragment);
    const row = element("div", "record-row");
    row.style.top = `${item.listIndex * ROW_HEIGHT}px`;
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", selected ? "true" : "false");
    if (selected) row.classList.add("selected");
    if (record.crc_valid === false) row.classList.add("bad-crc");

    const manager = element("span", "record-kind");
    const dot = element("i", "rmgr-dot");
    dot.style.setProperty("--rmgr-color", rmgrColors[record.rmid % rmgrColors.length]);
    manager.append(dot, element("span", "", record.rmgr));

    const type = element("span", "record-type-text");
    type.append(element("strong", "", record.record_type || `info ${hex(record.info, 2)}`));
    if (record.description && record.record_type !== record.description) {
      const remainder = record.description.slice((record.record_type || "").length).trim();
      if (remainder) type.append(element("small", "", remainder));
    }
    row.append(
      element("span", "mono", page.index),
      element("span", "mono", `#${record.id}`),
      element("span", "mono", record.lsn),
      manager,
      type,
      element("span", "mono", record.xid),
      element("span", "mono", formatBytes(fragment.size)),
      element("span", "mono", record.block_count),
      element("span", "mono", record.full_page_images)
    );
    row.title = `Page ${page.index}, record #${record.id}, fragment ${
      formatBytes(fragment.size)
    } | ${record.description || `${record.rmgr} ${record.record_type || ""}`}`;
    row.addEventListener(
      "click",
      () => selectPhysicalOffset(fragment.file_offset).catch(reportFragmentError)
    );
    rows.append(row);
  }
}

function handleRecordScroll() {
  if (state.selectedPage || !state.fragmentTotal) {
    window.clearTimeout(state.scrollTimer);
    renderVirtualRows();
    return;
  }
  const viewport = $("#record-viewport");
  const first = Math.max(0, Math.floor(viewport.scrollTop / ROW_HEIGHT) - 20);
  const last = first + Math.ceil(viewport.clientHeight / ROW_HEIGHT) + 40;
  const loadedEnd = state.fragmentOffset + state.filteredFragments.length;
  if (first < state.fragmentOffset || last > loadedEnd) {
    const offset = Math.min(
      Math.max(0, first),
      Math.max(0, state.fragmentTotal - FRAGMENT_WINDOW)
    );
    window.clearTimeout(state.scrollTimer);
    state.scrollTimer = window.setTimeout(() => {
      if (state.selectedPage) return;
      fetchFragmentWindow(offset).catch(reportFragmentError);
    }, 80);
  } else {
    window.clearTimeout(state.scrollTimer);
    renderVirtualRows();
  }
}

function resizeCanvas(canvas) {
  const ratio = window.devicePixelRatio || 1;
  const width = Math.max(1, canvas.clientWidth);
  const height = Math.max(1, canvas.clientHeight);
  canvas.width = Math.floor(width * ratio);
  canvas.height = Math.floor(height * ratio);
  const context = canvas.getContext("2d");
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  return { context, width, height };
}

function drawSegmentMap() {
  const canvas = $("#segment-map");
  const { context, width, height } = resizeCanvas(canvas);
  const segment = state.selectedSegment;
  context.clearRect(0, 0, width, height);
  context.fillStyle = "#e8ebe9";
  context.fillRect(0, 0, width, height);

  const bins = segment.map_bins;
  let runStart = 0;
  for (let index = 1; index <= bins.length; index += 1) {
    if (index < bins.length && bins[index] === bins[runStart]) continue;
    const rmid = bins[runStart];
    if (rmid >= 0) {
      const x = runStart / bins.length * width;
      const span = Math.max(1, (index - runStart) / bins.length * width);
      context.fillStyle = rmgrColors[rmid % rmgrColors.length];
      context.fillRect(x, 0, span, height - 14);
    }
    runStart = index;
  }

  const special = state.snapshot.regions.filter((region) => region.segment_id === segment.id);
  const regionColors = {
    "continuation": "#725ca8",
    "zero-fill": "#dce1de",
    "unparsed": "#b53a3a",
  };
  special.forEach((region) => {
    const x = region.file_offset / segment.size * width;
    const span = Math.max(1, region.size / segment.size * width);
    context.fillStyle = regionColors[region.kind];
    context.fillRect(x, 0, span, height - 14);
  });

  const pages = state.snapshot.pages.filter((page) => page.segment_id === segment.id);
  context.fillStyle = "#3f4a45";
  pages.forEach((page) => {
    const x = page.file_offset / segment.size * width;
    context.fillRect(x, height - 12, Math.max(1, page.header_size / segment.size * width), 12);
  });
  context.fillStyle = "#aeb6b2";
  const step = Math.max(1, Math.ceil(pages.length / Math.max(1, width / 3)));
  for (let index = 0; index < pages.length; index += step) {
    const x = pages[index].file_offset / segment.size * width;
    context.fillRect(x, height - 4, 1, 4);
  }

  if (state.selectedPage) {
    const x = state.selectedPage.file_offset / segment.size * width;
    const span = Math.max(2, state.selectedPage.size / segment.size * width);
    context.strokeStyle = "#54615b";
    context.lineWidth = 1;
    context.strokeRect(x, 0.5, span, height - 14);
  }

  if (state.selectedFragment) {
    const x = state.selectedFragment.file_offset / segment.size * width;
    const span = Math.max(2, state.selectedFragment.size / segment.size * width);
    context.strokeStyle = "#101713";
    context.lineWidth = 2;
    context.strokeRect(x, 1, span, height - 16);
  }

  const cursor = Math.min(width - 0.5, state.hexOffset / segment.size * width);
  context.beginPath();
  context.moveTo(cursor, 0);
  context.lineTo(cursor, height);
  context.strokeStyle = "#ffffff";
  context.lineWidth = 3;
  context.stroke();
  context.beginPath();
  context.moveTo(cursor, 0);
  context.lineTo(cursor, height);
  context.strokeStyle = "#101713";
  context.lineWidth = 1;
  context.stroke();
}

function fragmentAtOffset(offset) {
  let low = 0;
  let high = state.segmentFragments.length - 1;
  while (low <= high) {
    const middle = (low + high) >> 1;
    const item = state.segmentFragments[middle];
    if (offset < item.fragment.file_offset) high = middle - 1;
    else if (offset >= item.fragment.file_offset + item.fragment.size) low = middle + 1;
    else return item;
  }
  return null;
}

function pageAtOffset(offset) {
  const blockSize = state.selectedSegment.block_size;
  const pageIndex = Math.floor(offset / blockSize);
  return state.segmentPages[pageIndex] || null;
}

function regionAtOffset(offset) {
  let low = 0;
  let high = state.segmentRegions.length - 1;
  while (low <= high) {
    const middle = (low + high) >> 1;
    const region = state.segmentRegions[middle];
    if (offset < region.file_offset) high = middle - 1;
    else if (offset >= region.file_offset + region.size) low = middle + 1;
    else return region;
  }
  return null;
}

function recordLogicalOffset(item, fileOffset) {
  let logicalOffset = fileOffset - item.fragment.file_offset;
  for (const fragment of item.record.fragments) {
    if (fragment === item.fragment) break;
    logicalOffset += fragment.size;
  }
  return logicalOffset;
}

function byteTooltip(value, fileOffset, component) {
  const segment = state.selectedSegment;
  const page = pageAtOffset(fileOffset);
  const item = fragmentAtOffset(fileOffset);
  const region = regionAtOffset(fileOffset);
  const printable = value >= 32 && value <= 126
    ? ` | ASCII ${value === 32 ? "space" : String.fromCharCode(value)}`
    : "";
  const lines = [
    `Byte: 0x${value.toString(16).toUpperCase().padStart(2, "0")} (${value})${printable}`,
    `File offset: ${hex(fileOffset, 8)} (${formatNumber(fileOffset)})`,
    `LSN: ${formatLsn(parseLsn(segment.base_lsn) + BigInt(fileOffset))}`,
  ];

  if (page) {
    lines.push(
      `WAL page: ${page.index} | page offset ${hex(fileOffset - page.file_offset, 4)}`,
      `Page LSN: ${page.lsn} | ${formatBytes(page.size)} | ${
        page.valid ? "valid" : "invalid"
      }`
    );
    if (fileOffset < page.file_offset + page.header_size) {
      lines.push(
        `Physical region: WAL page header | ${page.header_size} B | ${
          page.flag_names.join(", ") || "no flags"
        } | remaining ${formatBytes(page.remaining_length)}`
      );
    }
  }

  if (item) {
    const { record, fragment } = item;
    const fragmentIndex = record.fragments.indexOf(fragment);
    const fragmentOffset = fileOffset - fragment.file_offset;
    const logicalOffset = recordLogicalOffset(item, fileOffset);
    lines.push(
      `Record: #${record.id} | ${record.rmgr} | ${
        record.record_type || `info ${hex(record.info, 2)}`
      }`,
      `Record LSN: ${record.lsn} | XID: ${record.xid}`,
      `Record size: ${formatBytes(record.total_length)} | ${
        record.block_count
      } block refs | ${record.full_page_images} FPI`,
      `Fragment: ${fragmentIndex + 1}/${record.fragments.length} | +${
        hex(fragmentOffset)
      } of ${formatBytes(fragment.size)}`,
      `Record offset: ${hex(logicalOffset)} (${logicalOffset})`
    );
    if (component) {
      lines.push(`Component: ${component.label} [${component.kind}]`);
      if (Number.isInteger(component.logical_offset)) {
        const componentOffset = logicalOffset - component.logical_offset;
        lines.push(
          `Component offset: ${hex(componentOffset)} of ${formatBytes(component.size)}`
        );
      }
    } else {
      lines.push("Component: decoded layout not loaded for this record");
    }
  } else if (component) {
    lines.push(`Component: ${component.label} [${component.kind}]`);
  }

  if (region && !item) {
    lines.push(
      `Physical region: ${region.label} [${region.kind}]`,
      `Region offset: ${hex(fileOffset - region.file_offset)} of ${
        formatBytes(region.size)
      }`
    );
  } else if (!item && !component && page
      && fileOffset >= page.file_offset + page.header_size && !region) {
    lines.push("Physical region: unclassified page bytes");
  }
  return lines.join("\n");
}

function updateOverviewStatus() {
  if (!state.selectedSegment) return;
  if (state.selectedPage) {
    $("#overview-status").textContent =
      `Page ${state.selectedPage.index} | ${
        formatNumber(state.segmentFragments.length)
      } record fragments`;
    return;
  }
  $("#overview-status").textContent = `${
    formatNumber(state.selectedSegment.page_count)
  } pages | ${formatNumber(state.selectedSegment.record_count)} records`;
}

function revealFragment(fragment) {
  const item = state.filteredFragments.find(
    (candidate) => sameFragment(candidate.fragment, fragment)
  );
  if (!item) return;
  const viewport = $("#record-viewport");
  const top = item.listIndex * ROW_HEIGHT;
  const bottom = top + ROW_HEIGHT;
  if (top < viewport.scrollTop) {
    viewport.scrollTop = top;
  } else if (bottom > viewport.scrollTop + viewport.clientHeight) {
    viewport.scrollTop = Math.max(0, bottom - viewport.clientHeight);
  }
}

async function selectPhysicalOffset(
  requestedOffset,
  {
    fallbackToFirstFragment = false,
    reveal = false,
    recordDetail = null,
  } = {}
) {
  const offset = Math.max(
    0,
    Math.min(requestedOffset, state.selectedSegment.size - 1)
  );
  const page = pageAtOffset(offset);
  if (!page) return null;
  const pageChanged = state.selectedPage?.id !== page.id;
  state.selectedPage = page;
  $("#page-jump").value = String(page.index);
  if (pageChanged || state.loadedPageId !== page.id) {
    const loaded = await loadPageFragments(page);
    if (!loaded || state.selectedPage?.id !== page.id) return null;
    await applyFilters();
  } else {
    updateOverviewStatus();
  }

  const selected = fragmentAtOffset(offset)
    || (fallbackToFirstFragment
      ? state.segmentFragments[0]
      : null);
  if (selected) {
    if (
      sameFragment(selected.fragment, state.selectedFragment)
      && state.selectedDetail
    ) {
      if (reveal) revealFragment(selected.fragment);
      renderVirtualRows();
      drawSegmentMap();
      updateFragmentNavigation();
      try {
        return await loadHex(offset);
      } catch (error) {
        $("#hex-status").textContent = `Unable to read WAL bytes: ${error.message}`;
        return null;
      }
    }
    return selectRecord(
      selected.record,
      offset,
      selected.fragment,
      reveal,
      recordDetail?.id === selected.record.id ? recordDetail : null
    );
  }

  clearRecordSelection();
  try {
    return await loadHex(offset);
  } catch (error) {
    $("#hex-status").textContent = `Unable to read WAL bytes: ${error.message}`;
    return null;
  }
}

function selectPage(page, requestedOffset = page.file_offset) {
  return selectPhysicalOffset(
    requestedOffset,
    { fallbackToFirstFragment: true }
  );
}

async function selectRecord(
  record,
  requestedOffset = record.file_offset,
  fragment = null,
  reveal = false,
  loadedDetail = null
) {
  state.selectedRecord = record;
  state.selectedFragment = fragment;
  state.selectedDetail = null;
  $("#record-jump").value = String(record.id);
  if (reveal && fragment) revealFragment(fragment);
  renderVirtualRows();
  drawSegmentMap();
  updateFragmentNavigation();
  renderSelectionSummary(record);
  const request = ++state.detailRequest;
  if (loadedDetail) {
    record.crc_valid = loadedDetail.crc_valid;
    state.selectedDetail = loadedDetail;
    renderVirtualRows();
    renderRecordDetail(loadedDetail);
  }
  try {
    if (!loadedDetail) {
      const response = await fetch(`/api/record/${record.id}`, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const detail = await response.json();
      if (request !== state.detailRequest) return;
      record.crc_valid = detail.crc_valid;
      state.selectedDetail = detail;
      renderVirtualRows();
      renderRecordDetail(detail);
    }
  } catch (error) {
    if (request === state.detailRequest) {
      $("#record-description").textContent = `Unable to load record details: ${error.message}`;
    }
  }
  if (request !== state.detailRequest) return;
  try {
    return await loadHex(requestedOffset);
  } catch (error) {
    if (request === state.detailRequest) {
      $("#hex-status").textContent = `Unable to read WAL bytes: ${error.message}`;
    }
    return null;
  }
}

function clearRecordSelection(message = "No record at selected byte") {
  state.selectedRecord = null;
  state.selectedFragment = null;
  state.selectedDetail = null;
  state.detailRequest += 1;
  $("#record-jump").value = "";
  $("#selection-lsn").textContent = "-";
  $("#selection-type").textContent = "";
  $("#record-description").textContent = message;
  $("#record-details").replaceChildren();
  $("#block-list").replaceChildren();
  $("#block-count").textContent = "0";
  $("#diagnostic-list").replaceChildren();
  $("#diagnostic-count").textContent = "0";
  $("#layout-legend").replaceChildren();
  const canvas = $("#record-map");
  const { context, width, height } = resizeCanvas(canvas);
  context.fillStyle = "#e8ebe9";
  context.fillRect(0, 0, width, height);
  renderVirtualRows();
  drawSegmentMap();
  updateFragmentNavigation();
}

function renderSelectionSummary(record) {
  $("#selection-lsn").textContent = record.lsn;
  $("#selection-type").textContent = `${record.rmgr} | ${record.record_type || hex(record.info, 2)}`;
  $("#record-description").textContent = record.description || "No pg_waldump description";
  $("#record-details").replaceChildren();
  $("#block-list").replaceChildren();
  $("#block-count").textContent = String(record.block_count);
  $("#layout-legend").replaceChildren();
  const canvas = $("#record-map");
  const { context, width, height } = resizeCanvas(canvas);
  context.fillStyle = "#e8ebe9";
  context.fillRect(0, 0, width, height);
}

function renderRecordDetail(record) {
  const details = $("#record-details");
  details.replaceChildren();
  addDetail(details, "Total length", `${formatNumber(record.total_length)} B`);
  addDetail(details, "Physical span", `${formatNumber(record.physical_span)} B`);
  addDetail(details, "Alignment", `${record.alignment_padding} B`);
  addDetail(details, "XID", record.xid);
  addDetail(details, "Previous LSN", record.previous_lsn);
  addDetail(details, "Rmgr ID", record.rmid);
  addDetail(details, "Info", hex(record.info, 2));
  addDetail(details, "Stored CRC", record.crc);
  addDetail(details, "Calculated CRC", record.calculated_crc || "not calculated");
  addDetail(
    details,
    "CRC valid",
    record.crc_valid === null ? "not checked" : record.crc_valid ? "yes" : "NO"
  );
  addDetail(details, "CRC checked by", record.crc_source || "-");
  addDetail(details, "Main data", `${record.main_data_length} B`);
  $("#record-description").textContent = record.description || "No pg_waldump description";
  renderBlocks(record.blocks);
  renderRecordMap(record);
  renderDiagnostics(record);
}

function renderBlocks(blocks) {
  const container = $("#block-list");
  container.replaceChildren();
  $("#block-count").textContent = String(blocks.length);
  if (!blocks.length) {
    container.append(element("div", "muted", "No block references"));
    return;
  }
  blocks.forEach((block) => {
    const item = element("div", "block-item");
    const title = element("div", "block-title");
    title.append(
      element("span", "", `Block reference #${block.id}`),
      element("span", "", `${block.fork} / ${block.block_number}`)
    );
    const relation = block.relation;
    const imageDetails = block.has_image
      ? [
        block.image_compression || "uncompressed",
        block.image_hole_length
          ? `${formatBytes(block.image_hole_length)} hole`
          : "",
      ].filter(Boolean).join(", ")
      : "";
    const flags = [
      block.has_image
        ? `FPI ${formatBytes(block.image_length)} stored (${imageDetails})`
        : "",
      block.has_data ? `data ${formatBytes(block.data_length)}` : "",
      block.will_init ? "will-init" : "",
    ].filter(Boolean).join(" | ");
    item.append(
      title,
      element("div", "block-meta",
        relation ? `${relation.tablespace}/${relation.database}/${relation.relation}` : "-"),
      element("div", "block-meta", flags || "reference only")
    );
    container.append(item);
  });
}

function renderRecordMap(record) {
  const canvas = $("#record-map");
  const { context, width, height } = resizeCanvas(canvas);
  context.clearRect(0, 0, width, height);
  context.fillStyle = "#3f4a45";
  context.fillRect(0, 0, width, height);
  const layoutSpan = record.physical_span + record.alignment_padding;
  record.components.forEach((component) => {
    record.fragments.forEach((fragment) => {
      const start = Math.max(component.logical_offset, fragment.logical_offset);
      const end = Math.min(
        component.logical_offset + component.size,
        fragment.logical_offset + fragment.size
      );
      if (start >= end) return;
      const physical = Number(parseLsn(fragment.lsn) - parseLsn(record.lsn))
        + start - fragment.logical_offset;
      const x = physical / layoutSpan * width;
      const span = Math.max(1, (end - start) / layoutSpan * width);
      context.fillStyle = layoutColors[component.kind] || "#b53a3a";
      context.fillRect(x, 0, span, height);
    });
  });
  if (record.alignment_padding) {
    const x = record.physical_span / layoutSpan * width;
    context.fillStyle = layoutColors["alignment-padding"];
    context.fillRect(x, 0, Math.max(2, width - x), height);
    context.fillStyle = "#775a08";
    for (let marker = x + 2; marker < width; marker += 5) {
      context.fillRect(marker, 0, 1, height);
    }
  }
  const legend = $("#layout-legend");
  legend.replaceChildren();
  const kinds = record.components.map((component) => component.kind);
  if (record.alignment_padding) kinds.push("alignment-padding");
  [...new Set(kinds)].forEach((kind) => {
    const item = element("span", "", kind.split("-").join(" "));
    item.style.setProperty("--layout-color", layoutColors[kind] || "#b53a3a");
    legend.append(item);
  });
}

function renderDiagnostics(record) {
  const items = state.snapshot.diagnostics.filter((item) => item.record_id === record.id);
  $("#diagnostic-count").textContent = String(items.length);
  const container = $("#diagnostic-list");
  container.replaceChildren();
  if (!items.length) {
    container.append(element("div", "muted", "No record diagnostics"));
    return;
  }
  items.forEach((item) => {
    const row = element("div", `diagnostic-item ${item.severity}`);
    row.append(element("strong", "", item.code), element("div", "", item.message));
    container.append(row);
  });
}

function logicalComponentAt(segmentId, fileOffset) {
  const record = state.selectedDetail;
  if (!record) return null;
  const lastFragment = record.fragments[record.fragments.length - 1];
  if (lastFragment && record.alignment_padding
      && lastFragment.segment_id === segmentId) {
    const paddingStart = lastFragment.file_offset + lastFragment.size;
    if (fileOffset >= paddingStart
        && fileOffset < paddingStart + record.alignment_padding) {
      return {
        kind: "alignment-padding",
        label: "MAXALIGN padding",
      };
    }
  }
  const fragment = record.fragments.find((item) => (
    item.segment_id === segmentId &&
    fileOffset >= item.file_offset &&
    fileOffset < item.file_offset + item.size
  ));
  if (!fragment) return null;
  const logical = fragment.logical_offset + fileOffset - fragment.file_offset;
  return record.components.find((component) => (
    logical >= component.logical_offset &&
    logical < component.logical_offset + component.size
  )) || null;
}

async function loadHex(offset) {
  const segment = state.selectedSegment;
  const aligned = Math.floor(Math.max(0, Math.min(offset, segment.size - 1)) / 16) * 16;
  const end = Math.min(segment.size, aligned + HEX_LENGTH);
  const request = ++state.hexRequest;
  const response = await fetch(`/api/segment/${segment.id}`, {
    headers: { Range: `bytes=${aligned}-${end - 1}` },
    cache: "no-store",
  });
  if (!response.ok && response.status !== 206) throw new Error(`HTTP ${response.status}`);
  const bytes = new Uint8Array(await response.arrayBuffer());
  if (request !== state.hexRequest) return null;
  state.hexOffset = aligned;
  renderHex(bytes, aligned);
  drawSegmentMap();
  updateFragmentNavigation();
  return aligned;
}

function renderHex(bytes, fileOffset) {
  const body = $("#hex-table");
  body.replaceChildren();
  const segment = state.selectedSegment;
  for (let rowOffset = 0; rowOffset < bytes.length; rowOffset += 16) {
    const row = element("tr");
    row.append(element("td", "hex-address", hex(fileOffset + rowOffset, 8)));
    const byteCell = element("td", "hex-bytes");
    let ascii = "";
    for (let index = 0; index < 16; index += 1) {
      if (rowOffset + index >= bytes.length) {
        byteCell.append(element("span", "hex-byte", ""));
        ascii += " ";
        continue;
      }
      const value = bytes[rowOffset + index];
      const offset = fileOffset + rowOffset + index;
      const component = logicalComponentAt(segment.id, offset);
      const node = element(
        "span",
        `hex-byte ${component?.kind || ""}`,
        value.toString(16).padStart(2, "0")
      );
      node.title = byteTooltip(value, offset, component);
      if (component) {
        node.classList.add("selected-byte");
      }
      byteCell.append(node);
      ascii += value >= 32 && value <= 126 ? String.fromCharCode(value) : ".";
    }
    row.append(byteCell, element("td", "hex-ascii", ascii));
    body.append(row);
  }
  $("#offset-jump").value = hex(fileOffset);
  $("#hex-status").textContent =
    `${segment.name} | file ${hex(fileOffset)} | LSN ${
      formatLsn(parseLsn(segment.base_lsn) + BigInt(fileOffset))
    }`;
}

async function selectSegment(segmentId, selectInitialRecord = true) {
  const segment = state.snapshot.segments.find((item) => item.id === segmentId);
  if (!segment) return;
  state.fragmentRequest += 1;
  state.detailRequest += 1;
  state.hexRequest += 1;
  state.hexOffset = 0;
  state.selectedSegment = segment;
  state.segmentPages = state.snapshot.pages
    .filter((page) => page.segment_id === segment.id)
    .sort((a, b) => a.file_offset - b.file_offset);
  state.segmentFragments = [];
  state.matchedFragments = [];
  state.filteredFragments = [];
  state.fragmentTotal = 0;
  state.fragmentOffset = 0;
  state.loadedPageId = null;
  state.segmentRegions = state.snapshot.regions
    .filter((region) => region.segment_id === segment.id)
    .sort((left, right) => left.file_offset - right.file_offset);
  state.selectedRecord = null;
  state.selectedFragment = null;
  state.selectedPage = null;
  state.selectedDetail = null;
  $("#segment-select").value = String(segment.id);
  const pageJump = $("#page-jump");
  pageJump.value = "";
  pageJump.max = String(Math.max(0, state.segmentPages.length - 1));
  pageJump.placeholder = `0-${Math.max(0, state.segmentPages.length - 1)}`;
  renderSegmentDetails();
  $("#record-spacer").style.height = "0";
  $("#record-rows").replaceChildren();
  $("#record-count").textContent = "";
  updateOverviewStatus();
  drawSegmentMap();
  if (selectInitialRecord && state.segmentPages.length) {
    await selectPage(state.segmentPages[0]);
  } else if (!state.segmentPages.length) {
    clearRecordSelection("No records in this segment");
    await loadHex(0);
  }
}

function populateResourceManagers() {
  const select = $("#rmgr-filter");
  state.snapshot.resource_managers.forEach((manager) => {
    const option = element("option", "", manager);
    option.value = manager;
    select.append(option);
  });
}

async function goToRecord(record) {
  const fragment = record.fragments.find(
    (item) => item.segment_id === state.selectedSegment.id
  ) || record.fragments[0];
  if (!fragment) return;
  if (fragment.segment_id !== state.selectedSegment.id) {
    await selectSegment(fragment.segment_id, false);
  }
  await selectPhysicalOffset(
    fragment.file_offset,
    { reveal: true, recordDetail: record }
  );
}

function parseHexJump(value) {
  const input = value.trim();
  if (!input) return { error: "Enter a file offset or LSN" };

  let offset;
  if (/^[0-9a-f]+\/[0-9a-f]{1,8}$/i.test(input)) {
    const lsn = parseLsn(input);
    const base = parseLsn(state.selectedSegment.base_lsn);
    const difference = lsn - base;
    if (difference < 0n || difference >= BigInt(state.selectedSegment.size)) {
      return { error: "LSN is outside the selected segment" };
    }
    offset = Number(difference);
  } else if (/^0x[0-9a-f]+$/i.test(input)) {
    offset = Number.parseInt(input.slice(2), 16);
  } else if (/^\d+$/.test(input)) {
    offset = Number.parseInt(input, 10);
  } else {
    return { error: "Use hexadecimal, decimal, or an LSN such as 0/01001000" };
  }

  if (!Number.isSafeInteger(offset) || offset < 0 || offset >= state.selectedSegment.size) {
    return { error: "File offset is outside the selected segment" };
  }
  return { offset };
}

let layoutFrame = null;

function scheduleLayoutRefresh() {
  if (layoutFrame !== null) return;
  layoutFrame = requestAnimationFrame(() => {
    layoutFrame = null;
    renderVirtualRows();
    if (!state.selectedSegment) return;
    drawSegmentMap();
    if (state.selectedDetail) renderRecordMap(state.selectedDetail);
  });
}

function hexPaneBounds() {
  const explorer = $(".explorer");
  const overviewHeight = $(".segment-overview").getBoundingClientRect().height;
  const separatorHeight = $("#hex-resizer").getBoundingClientRect().height;
  const minimumRecordHeight = window.innerWidth <= 760 ? 150 : 170;
  const maximum = Math.max(
    140,
    explorer.clientHeight - overviewHeight - separatorHeight - minimumRecordHeight
  );
  return { minimum: Math.min(140, maximum), maximum };
}

function setHexPaneHeight(height, persist = false) {
  const bounds = hexPaneBounds();
  const value = Math.round(Math.max(bounds.minimum, Math.min(bounds.maximum, height)));
  $(".explorer").style.setProperty("--hex-pane-height", `${value}px`);
  const resizer = $("#hex-resizer");
  resizer.setAttribute("aria-valuemin", String(bounds.minimum));
  resizer.setAttribute("aria-valuemax", String(bounds.maximum));
  resizer.setAttribute("aria-valuenow", String(value));
  resizer.setAttribute("aria-valuetext", `${value} pixels`);
  if (persist) {
    try {
      localStorage.setItem(HEX_PANE_STORAGE_KEY, String(value));
    } catch (error) {
      console.debug("Unable to persist pane height", error);
    }
  }
  scheduleLayoutRefresh();
}

function currentHexPaneHeight() {
  return $("#hex-pane").getBoundingClientRect().height;
}

function restoreHexPaneHeight() {
  let value = null;
  try {
    value = Number.parseInt(localStorage.getItem(HEX_PANE_STORAGE_KEY), 10);
  } catch (error) {
    console.debug("Unable to restore pane height", error);
  }
  setHexPaneHeight(Number.isFinite(value) ? value : currentHexPaneHeight());
}

function setupHexResizer() {
  const resizer = $("#hex-resizer");
  let drag = null;

  const finishDrag = (event) => {
    if (!drag) return;
    if (event && resizer.hasPointerCapture(event.pointerId)) {
      resizer.releasePointerCapture(event.pointerId);
    }
    drag = null;
    resizer.classList.remove("active");
    document.body.classList.remove("is-resizing");
    setHexPaneHeight(currentHexPaneHeight(), true);
  };

  resizer.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    drag = {
      pointerId: event.pointerId,
      startY: event.clientY,
      startHeight: currentHexPaneHeight(),
    };
    resizer.setPointerCapture(event.pointerId);
    resizer.classList.add("active");
    document.body.classList.add("is-resizing");
    event.preventDefault();
  });
  resizer.addEventListener("pointermove", (event) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    setHexPaneHeight(drag.startHeight + drag.startY - event.clientY);
  });
  resizer.addEventListener("pointerup", finishDrag);
  resizer.addEventListener("pointercancel", finishDrag);
  resizer.addEventListener("dblclick", () => {
    setHexPaneHeight(DEFAULT_HEX_PANE_HEIGHT, true);
  });
  resizer.addEventListener("keydown", (event) => {
    const increments = {
      ArrowUp: 24,
      ArrowDown: -24,
      PageUp: 80,
      PageDown: -80,
    };
    if (event.key in increments) {
      setHexPaneHeight(currentHexPaneHeight() + increments[event.key], true);
      event.preventDefault();
    } else if (event.key === "Home" || event.key === "Enter") {
      setHexPaneHeight(DEFAULT_HEX_PANE_HEIGHT, true);
      event.preventDefault();
    } else if (event.key === "End") {
      setHexPaneHeight(hexPaneBounds().maximum, true);
      event.preventDefault();
    }
  });
  restoreHexPaneHeight();
}

function sidePaneElements(side) {
  return {
    pane: side === "left" ? $("#filter-pane") : $("#inspector"),
    resizer: side === "left" ? $("#left-resizer") : $("#right-resizer"),
    property: side === "left" ? "--left-pane-width" : "--right-pane-width",
  };
}

function sidePaneBounds(side) {
  const workspace = $(".workspace");
  const left = sidePaneElements("left");
  const right = sidePaneElements("right");
  const leftVisible = getComputedStyle(left.resizer).display !== "none";
  const rightVisible = getComputedStyle(right.resizer).display !== "none";
  const handles = (leftVisible ? left.resizer.offsetWidth : 0)
    + (rightVisible ? right.resizer.offsetWidth : 0);
  const otherWidth = side === "left"
    ? (rightVisible ? right.pane.getBoundingClientRect().width : 0)
    : (leftVisible ? left.pane.getBoundingClientRect().width : 0);
  const minimumCenter = window.innerWidth <= 1100 ? 500 : 520;
  const minimum = side === "left" ? 190 : 260;
  const preferredMaximum = side === "left" ? 420 : 520;
  const available = workspace.clientWidth - handles - otherWidth - minimumCenter;
  const maximum = Math.max(minimum, Math.min(preferredMaximum, available));
  return { minimum: Math.min(minimum, maximum), maximum };
}

function currentSidePaneWidth(side) {
  return sidePaneElements(side).pane.getBoundingClientRect().width;
}

function setSidePaneWidth(side, width, persist = false) {
  const elements = sidePaneElements(side);
  const bounds = sidePaneBounds(side);
  const value = Math.round(Math.max(bounds.minimum, Math.min(bounds.maximum, width)));
  $(".workspace").style.setProperty(elements.property, `${value}px`);
  elements.resizer.setAttribute("aria-valuemin", String(bounds.minimum));
  elements.resizer.setAttribute("aria-valuemax", String(bounds.maximum));
  elements.resizer.setAttribute("aria-valuenow", String(value));
  elements.resizer.setAttribute("aria-valuetext", `${value} pixels`);
  if (persist) {
    try {
      localStorage.setItem(SIDE_PANE_STORAGE_KEYS[side], String(value));
    } catch (error) {
      console.debug(`Unable to persist ${side} pane width`, error);
    }
  }
  scheduleLayoutRefresh();
}

function restoreSidePaneWidth(side) {
  const elements = sidePaneElements(side);
  let value = null;
  try {
    value = Number.parseInt(localStorage.getItem(SIDE_PANE_STORAGE_KEYS[side]), 10);
  } catch (error) {
    console.debug(`Unable to restore ${side} pane width`, error);
  }
  const restored = Number.isFinite(value) ? value : DEFAULT_SIDE_PANE_WIDTHS[side];
  if (getComputedStyle(elements.resizer).display === "none") {
    $(".workspace").style.setProperty(elements.property, `${restored}px`);
  } else {
    setSidePaneWidth(side, restored);
  }
}

function setupColumnResizer(side) {
  const elements = sidePaneElements(side);
  const resizer = elements.resizer;
  let drag = null;

  const finishDrag = (event) => {
    if (!drag) return;
    if (event && resizer.hasPointerCapture(event.pointerId)) {
      resizer.releasePointerCapture(event.pointerId);
    }
    drag = null;
    resizer.classList.remove("active");
    document.body.classList.remove("is-column-resizing");
    setSidePaneWidth(side, currentSidePaneWidth(side), true);
  };

  resizer.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    drag = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startWidth: currentSidePaneWidth(side),
    };
    resizer.setPointerCapture(event.pointerId);
    resizer.classList.add("active");
    document.body.classList.add("is-column-resizing");
    event.preventDefault();
  });
  resizer.addEventListener("pointermove", (event) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    const movement = event.clientX - drag.startX;
    setSidePaneWidth(
      side,
      drag.startWidth + (side === "left" ? movement : -movement)
    );
  });
  resizer.addEventListener("pointerup", finishDrag);
  resizer.addEventListener("pointercancel", finishDrag);
  resizer.addEventListener("dblclick", () => {
    setSidePaneWidth(side, DEFAULT_SIDE_PANE_WIDTHS[side], true);
  });
  resizer.addEventListener("keydown", (event) => {
    const direction = side === "left" ? 1 : -1;
    const increments = {
      ArrowRight: 24 * direction,
      ArrowLeft: -24 * direction,
      PageDown: 80 * direction,
      PageUp: -80 * direction,
    };
    if (event.key in increments) {
      setSidePaneWidth(side, currentSidePaneWidth(side) + increments[event.key], true);
      event.preventDefault();
    } else if (event.key === "Home" || event.key === "Enter") {
      setSidePaneWidth(side, DEFAULT_SIDE_PANE_WIDTHS[side], true);
      event.preventDefault();
    } else if (event.key === "End") {
      setSidePaneWidth(side, sidePaneBounds(side).maximum, true);
      event.preventDefault();
    }
  });
}

function setupColumnResizers() {
  setupColumnResizer("left");
  setupColumnResizer("right");
  restoreSidePaneWidth("right");
  restoreSidePaneWidth("left");
}

function reportFragmentError(error) {
  $("#record-count").textContent = `Unable to load fragments: ${error.message}`;
}

function refreshFilters(resetScroll = true) {
  applyFilters(resetScroll).catch(reportFragmentError);
}

function setupEvents() {
  setupHexResizer();
  setupColumnResizers();
  $("#segment-select").addEventListener("change", (event) => {
    selectSegment(Number(event.target.value)).catch(reportFragmentError);
  });
  $("#record-search").addEventListener("input", () => {
    if (!state.selectedPage) state.fragmentRequest += 1;
    window.clearTimeout(state.filterTimer);
    state.filterTimer = window.setTimeout(refreshFilters, 200);
  });
  $("#rmgr-filter").addEventListener("change", () => refreshFilters());
  $("#fpi-filter").addEventListener("change", () => refreshFilters());
  $("#crc-filter").addEventListener("change", () => refreshFilters());
  $("#record-viewport").addEventListener("scroll", handleRecordScroll);
  $("#fragment-prev").addEventListener("click", () => {
    navigateFragment(-1).catch(reportFragmentError);
  });
  $("#fragment-next").addEventListener("click", () => {
    navigateFragment(1).catch(reportFragmentError);
  });
  $("#record-jump").addEventListener("input", (event) => {
    event.target.setCustomValidity("");
  });
  $("#record-jump-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = $("#record-jump");
    const recordId = Number(input.value);
    const maximum = Math.max(0, state.snapshot.summary.record_count - 1);
    if (
      !Number.isInteger(recordId)
      || recordId < 0
      || recordId >= state.snapshot.summary.record_count
    ) {
      input.setCustomValidity(
        `Enter a record from 0 to ${maximum}`
      );
      input.reportValidity();
      return;
    }
    input.setCustomValidity("");
    try {
      const response = await fetch(`/api/record/${recordId}`, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      await goToRecord(await response.json());
    } catch (error) {
      input.setCustomValidity(`Unable to load record: ${error.message}`);
      input.reportValidity();
    }
  });
  $("#clear-page-filter").addEventListener("click", () => {
    state.fragmentRequest += 1;
    state.selectedPage = null;
    state.loadedPageId = null;
    state.segmentFragments = [];
    $("#page-jump").value = "";
    refreshFilters();
    drawSegmentMap();
  });
  $("#page-jump").addEventListener("input", (event) => {
    event.target.setCustomValidity("");
  });
  $("#page-jump-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = $("#page-jump");
    const pageIndex = Number(input.value);
    const page = Number.isInteger(pageIndex) ? state.segmentPages[pageIndex] : null;
    if (!page || page.index !== pageIndex) {
      input.setCustomValidity(
        `Enter a page from 0 to ${Math.max(0, state.segmentPages.length - 1)}`
      );
      input.reportValidity();
      return;
    }
    input.setCustomValidity("");
    try {
      await selectPage(page);
    } catch (error) {
      input.setCustomValidity(`Unable to load page: ${error.message}`);
      input.reportValidity();
    }
  });
  $("#segment-map").addEventListener("click", (event) => {
    const rect = event.currentTarget.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    const offset = Math.min(
      state.selectedSegment.size - 1,
      Math.floor(ratio * state.selectedSegment.size)
    );
    const page = pageAtOffset(offset);
    if (page) selectPage(page, offset).catch(reportFragmentError);
  });
  $("#segment-map").addEventListener("mousemove", (event) => {
    const rect = event.currentTarget.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    const offset = Math.min(
      state.selectedSegment.size - 1,
      Math.floor(ratio * state.selectedSegment.size)
    );
    const page = pageAtOffset(offset);
    const selected = fragmentAtOffset(offset);
    const details = [
      page ? `Page ${page.index}` : "",
      formatLsn(parseLsn(state.selectedSegment.base_lsn) + BigInt(offset)),
      selected
        ? `record #${selected.record.id} ${selected.record.rmgr} ${
          selected.record.record_type || ""
        }`
        : "",
    ].filter(Boolean);
    event.currentTarget.title = details.join(" | ");
  });
  $("#hex-prev").addEventListener("click", () => {
    selectPhysicalOffset(
      Math.max(0, state.hexOffset - HEX_LENGTH)
    ).catch(reportFragmentError);
  });
  $("#hex-next").addEventListener("click", () => {
    selectPhysicalOffset(
      state.hexOffset + HEX_LENGTH
    ).catch(reportFragmentError);
  });
  const jump = async () => {
    const input = $("#offset-jump");
    const result = parseHexJump(input.value);
    if (result.error) {
      input.setCustomValidity(result.error);
      input.reportValidity();
      return;
    }
    input.setCustomValidity("");
    const previous = state.hexOffset;
    try {
      const loaded = await selectPhysicalOffset(result.offset);
      if (loaded === previous) {
        $("#hex-status").textContent += " | already visible";
      }
    } catch (error) {
      input.setCustomValidity(`Unable to read WAL bytes: ${error.message}`);
      input.reportValidity();
    }
  };
  $("#offset-button").addEventListener("click", jump);
  $("#offset-jump").addEventListener("input", (event) => {
    event.target.setCustomValidity("");
  });
  $("#offset-jump").addEventListener("keydown", (event) => {
    if (event.key === "Enter") jump();
  });
  window.addEventListener("resize", () => {
    setHexPaneHeight(currentHexPaneHeight());
    if (getComputedStyle($("#left-resizer")).display !== "none") {
      setSidePaneWidth("left", currentSidePaneWidth("left"));
    }
    if (getComputedStyle($("#right-resizer")).display !== "none") {
      setSidePaneWidth("right", currentSidePaneWidth("right"));
    }
    if (!state.selectedSegment) return;
    drawSegmentMap();
    if (state.selectedDetail) renderRecordMap(state.selectedDetail);
    renderVirtualRows();
  });
}

async function start() {
  const loading = $("#loading");
  try {
    setupEvents();
    const response = await fetch("/api/snapshot", { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    state.snapshot = await response.json();
    if (
      state.snapshot.schema_version !== 2
      || !Array.isArray(state.snapshot.resource_managers)
      || !state.snapshot.segments.every((segment) => Array.isArray(segment.map_bins))
    ) {
      throw new Error("Viewer metadata is outdated; restart pg_walviz");
    }
    renderHeader();
    populateResourceManagers();
    const recordJump = $("#record-jump");
    const maximumRecord = Math.max(0, state.snapshot.summary.record_count - 1);
    recordJump.max = String(maximumRecord);
    recordJump.placeholder = `0-${maximumRecord}`;
    await selectSegment(state.snapshot.segments[0].id);
    loading.remove();
    document.documentElement.dataset.ready = "true";
    console.info("pg_walviz viewer ready", state.snapshot.summary);
  } catch (error) {
    loading.textContent = `Unable to load WAL: ${error.message}`;
    loading.classList.add("error");
  }
}

await start();
