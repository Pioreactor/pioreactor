import { downloadBlob } from "../utils/download";
import { cloneChartSvg } from "../utils/chartExport";
import useChartOverlays from "../hooks/useChartOverlays";
import useChartTheme from "../theme/useChartTheme";
import { uiColors } from "../theme/colors";
import {
  useCallback,
  useEffect,
  useEffectEvent,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import IconButton from "@mui/material/IconButton";
import Tooltip from "@mui/material/Tooltip";
import CircularProgress from "@mui/material/CircularProgress";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import DownloadIcon from "@mui/icons-material/Download";
import EmptyState from "./EmptyState";
import {
  Point,
  VictoryChart,
  VictoryLabel,
  VictoryAxis,
  VictoryLine,
  VictoryScatter,
  VictoryGroup,
  VictoryLegend,
  VictoryTooltip,
  VictoryVoronoiContainer,
  TextSize,
  createContainer
} from "victory";
import dayjs from 'dayjs';
import utc from 'dayjs/plugin/utc';
import { experimentPathSegment } from "../utils/url";
import { compareNatural } from "../utils/naturalSort";
import { Box } from "@mui/material";

// Activate the UTC plugin
dayjs.extend(utc);

const sensorRe = /^(.*)-(\d+)$/;
const MS_PER_HOUR = 60 * 60 * 1000;
const DOWNSAMPLED_TARGET_POINTS = 1400;
const EMPTY_SERIES = {};
// Live points are buffered and committed in batches so each MQTT message doesn't redraw the chart.
const LIVE_FLUSH_INTERVAL_MS = 5000;
const HIDDEN_LIVE_FLUSH_INTERVAL_MS = 60 * 1000;

function toArray(thing){
   if (Array.isArray(thing)){
      return thing
  } else {
    return [thing]
  }
}

const splitPartitionedName = (name) => {
  const match = name.match(sensorRe);
  if (!match) {
    return { base: name, suffix: null };
  }
  return { base: match[1], suffix: match[2] };
};

// Sensor identity remains readable when hues are similar or colors cannot be distinguished.
const sensorStyles = {
  "90": { symbol: "circle", dash: undefined },
  "45": { symbol: "triangleUp", dash: "8,4" },
  "135": { symbol: "square", dash: "3,3" },
  "180": { symbol: "diamond", dash: "8,3,2,3" },
};

// Vertical layout: the plot area keeps a fixed height and the legend grows below the x-axis.
const PLOT_TOP = 50;
const PLOT_HEIGHT = 195;
const PLOT_LEFT = 70;
const PLOT_RIGHT = 50;
const AXIS_LABEL_SPACE = 40;
const LEGEND_Y = PLOT_TOP + PLOT_HEIGHT + AXIS_LABEL_SPACE;
const PRIMARY_SERIES_KEY = "/primary";
const LEGEND_FONT_SIZE = 13;
const LEGEND_SYMBOL_SPACER = 6;
const LEGEND_ROW_GUTTER = 5;
const LEGEND_SYMBOL_SIZE = 6.5;
const LEGEND_GUTTER = 15;
// Victory sizes each legend column to its widest item: label + symbol + spacer + gutter.
const LEGEND_ITEM_OVERHEAD = LEGEND_SYMBOL_SIZE + LEGEND_SYMBOL_SPACER + LEGEND_GUTTER;
// Longer labels are shortened in the middle so one long name doesn't take a whole row.
const LEGEND_MAX_LABEL_WIDTH = 220;
// Mirrors Victory's legend row height: label height (x1.15 when it has capitals or digits, x1.05
// overlap margin) + symbol spacer + row gutter. Reserving less clips the bottom rows.
const LEGEND_ROW_HEIGHT =
  Math.ceil(LEGEND_FONT_SIZE * 1.15 * 1.05) + LEGEND_SYMBOL_SPACER + LEGEND_ROW_GUTTER;

const dropPointsBefore = (data, cutoff) => {
  if (!data.length || data[0].x >= cutoff) {
    return data;
  }
  const firstKeptIndex = data.findIndex((point) => point.x >= cutoff);
  return firstKeptIndex === -1 ? [] : data.slice(firstKeptIndex);
};

// Once a series outgrows its budget, resample it to half the budget on an even time grid,
// keeping the point nearest each grid time and always the newest point. Sampling by time
// rather than by index means repeated compaction doesn't keep thinning older history while
// dense recent live points survive; nearest (not first-after) avoids losing already-sparse
// points to aliasing on each pass.
export const thinSeriesData = (data, maxPoints) => {
  if (data.length <= maxPoints) {
    return data;
  }
  const targetPoints = Math.floor(maxPoints / 2);
  const lastIndex = data.length - 1;
  const firstX = data[0].x;
  const span = data[lastIndex].x - firstX;
  const thinned = [];
  let index = 0;
  for (let i = 0; i < targetPoints - 1; i++) {
    const targetX = firstX + (span * i) / (targetPoints - 1);
    while (index < lastIndex && data[index].x < targetX) {
      index++;
    }
    const previous = data[index - 1];
    if (
      previous &&
      previous !== thinned[thinned.length - 1] &&
      targetX - previous.x < data[index].x - targetX
    ) {
      index--;
    }
    if (index === lastIndex) {
      break;
    }
    if (thinned[thinned.length - 1] !== data[index]) {
      thinned.push(data[index]);
    }
  }
  thinned.push(data[lastIndex]);
  return thinned;
};

// Only sensor-partitioned series carry a "-<angle>" suffix; unit names like `pio-1` keep theirs.
export const resolveUnitColor = (name, colorMap, isPartitionedBySensor) =>
  colorMap?.[isPartitionedBySensor ? splitPartitionedName(name).base : name];

// Cover the entire plot, including domain padding and zoomed ranges.
function ReferenceLine({ scale, data, style }) {
  if (!data.length) return null;
  const [x1, x2] = scale.x.range();
  const y = scale.y(data[0].y);
  return <line x1={x1} x2={x2} y1={y} y2={y} style={style} />;
}

function LegendSymbol(props) {
  if (!props.datum.line) return <Point {...props} />;
  const { x, y, events, style, datum } = props;
  return (
    <g {...events} style={{ cursor: "pointer", opacity: style.opacity }}>
      <rect x={x - 12} y={y - 9} width={24} height={18} fill="transparent" />
      <line x1={x - 12} x2={x + 12} y1={y} y2={y} stroke={style.stroke} strokeWidth={2} strokeDasharray={datum.dash} />
    </g>
  );
}

function Chart(props) {
  const chartTheme = useChartTheme();
  const {
    allowZoom,
    byDuration,
    chartKey,
    client,
    config,
    dataSource,
    dataSourceColumn,
    downSample,
    experiment,
    experimentStartTime,
    fixedDecimals,
    interpolation,
    isLiveChart,
    isPartitionedBySensor,
    lookback,
    payloadKey,
    relabelMap,
    scheduleHistory,
    seriesLabel = "Measured",
    showEmptyTimeRangeMessage,
    subscribeToTopic,
    title,
    topic,
    unit,
    unitsColorMap,
    unsubscribeFromTopic,
    yAxisDomain,
    yAxisLabel,
    yTransformation,
  } = props;

  const topics = useMemo(() => toArray(topic), [topic]);
  const chartContainerRef = useRef(null);
  const [chartWidth, setChartWidth] = useState(600);
  const [measurements, setMeasurements] = useState(EMPTY_SERIES);
  const [hiddenSeries, setHiddenSeries] = useState(() => new Set());
  const [hoveredSeries, setHoveredSeries] = useState(null);
  const [historyResult, setHistoryResult] = useState(null);
  const [exportAnchorEl, setExportAnchorEl] = useState(null);
  const pendingPointsRef = useRef(new Map());
  const flushTimerRef = useRef(null);

  const historyRequest = useMemo(() => {
    const queryParams = new URLSearchParams({
      target_points: downSample ? DOWNSAMPLED_TARGET_POINTS : 1000000,
      lookback,
      // A changed time zero must not reuse history cached before the edit.
      started_at: experimentStartTime,
    });
    const basePath = unit
      ? `/api/workers/${unit}/experiments/${experimentPathSegment(experiment)}/time_series/${dataSource}`
      : `/api/experiments/${experimentPathSegment(experiment)}/time_series/${dataSource}`;
    const columnSegment = dataSourceColumn ? `/${dataSourceColumn}` : "";
    return { url: `${basePath}${columnSegment}?${queryParams}` };
  }, [dataSource, dataSourceColumn, downSample, experiment, experimentStartTime, lookback, unit]);
  const rangeHistoryResult = historyResult?.request === historyRequest ? historyResult : null;
  const waitingForHistory = lookback !== 0 && !rangeHistoryResult;
  const emptyTimeRange = showEmptyTimeRangeMessage && rangeHistoryResult?.succeeded
    && !Object.values(measurements).some(({ data }) => data.length > 0);

  const ChartContainer = useMemo(
    () => (allowZoom ? createContainer("zoom", "voronoi") : VictoryVoronoiContainer),
    [allowZoom]
  );

  const channelAngleMap = useMemo(() => {
    const rawMap = config?.["od_config.photodiode_channel"] || {};
    const entries = Object.entries(rawMap)
      .filter(([, angle]) => angle && angle !== "REF")
      .map(([channel, angle]) => [String(channel), String(angle)]);
    return Object.fromEntries(entries);
  }, [config]);

  // Chart descriptors provide legacy JavaScript functions for y-axis transformations.
  const transform = useMemo(() => (
    yTransformation && yTransformation !== "(y) => y" ? eval(yTransformation) : null
  ), [yTransformation]);

  const experimentStartMs = useMemo(
    () => dayjs.utc(experimentStartTime).valueOf(),
    [experimentStartTime]
  );

  const overlays = useChartOverlays(props, measurements, experimentStartMs);
  const seriesMap = useMemo(() => {
    const series = { ...measurements, ...overlays };
    // Victory computes domains from the input data before applying accessors.
    // Supply displayed values for the domain, plotted points and tooltips alike.
    if (transform) {
      const convert = (points) => points.map(({ x, y }) => ({ x, y: transform(y) }));
      for (const [name, line] of Object.entries(series)) {
        if (line.constant) continue;
        series[name] = line.segments
          ? { ...line, segments: line.segments.map(convert) }
          : { ...line, data: convert(line.data) };
      }
    }
    return series;
  }, [measurements, overlays, transform]);

  // An effect event, so a new color map identity doesn't refetch history or resubscribe.
  const getUnitColor = useEffectEvent((name) => resolveUnitColor(name, unitsColorMap, isPartitionedBySensor));

  const getSensorStyle = useCallback((name) => (
    isPartitionedBySensor
      ? sensorStyles[splitPartitionedName(name).suffix] || sensorStyles["90"]
      : sensorStyles["90"]
  ), [isPartitionedBySensor]);

  // Splits a series' display label into a shortenable head and a tail that is always kept,
  // so names that differ only at the end (pio01, pio02) and sensor angles stay distinguishable.
  const seriesLabelParts = useCallback(
    (name) => {
      const relabel = (unitName) => relabelMap?.[unitName] || unitName;
      if (overlays[name]?.constant) return { head: overlays[name].label, tail: "" };
      if (overlays[name]) {
        return { head: relabel(overlays[name].unitName), tail: ` · ${overlays[name].label}` };
      }
      const { base, suffix } = isPartitionedBySensor
        ? splitPartitionedName(name)
        : { base: name, suffix: null };
      const display = suffix ? relabel(base) : relabel(name);
      const tail = display.slice(-2) + (suffix ? `-${suffix}°` : "");
      return { head: display.slice(0, -2), tail };
    },
    [isPartitionedBySensor, overlays, relabelMap]
  );

  const seriesDisplayName = useCallback(
    (name) => {
      const { head, tail } = seriesLabelParts(name);
      return head + tail;
    },
    [seriesLabelParts]
  );

  // Legend and draw order follow the display label, not server or live-arrival order.
  const names = useMemo(
    () => Object.keys(seriesMap).sort((a, b) => compareNatural(seriesDisplayName(a), seriesDisplayName(b))),
    [seriesMap, seriesDisplayName]
  );

  // Measured the way VictoryLegend measures its labels, so the layout matches what it draws.
  const measureLegendLabel = useCallback(
    (text) =>
      TextSize.approximateTextSize(text, {
        fontSize: LEGEND_FONT_SIZE,
        fontFamily: chartTheme.theme.legend.style.labels.fontFamily,
      }).width,
    [chartTheme]
  );

  const createToolTip = useCallback(
    (d) => {
      let xValue;
      const label = d.datum.childName ? seriesDisplayName(d.datum.childName) : "unknown";
      try {
        if (byDuration) {
          xValue = `${d.datum.x.toFixed(2)} hours elapsed`;
        } else {
          xValue = dayjs(d.datum.x).format("MMM DD HH:mm");
        }
      } catch {
        xValue = d.datum.x;
      }

      const rounded = Math.round(d.datum.y * 10 ** fixedDecimals) / 10 ** fixedDecimals;
      return `${xValue}\n${label}: ${rounded}`;
    },
    [byDuration, fixedDecimals, seriesDisplayName]
  );

  const mapPartitionedSeriesName = useCallback(
    (seriesName) => {
      if (!isPartitionedBySensor) {
        return seriesName;
      }
      const { base, suffix } = splitPartitionedName(seriesName);
      if (!suffix) {
        return seriesName;
      }
      const angle = channelAngleMap[suffix];
      if (!angle) {
        return null;
      }
      return `${base}-${angle}`;
    },
    [channelAngleMap, isPartitionedBySensor]
  );

  const shouldIncludeUnit = useCallback(
    (seriesName) => {
      if (!unit) {
        return true;
      }
      if (!isPartitionedBySensor) {
        return seriesName === unit;
      }
      const { base } = splitPartitionedName(seriesName);
      return base === unit;
    },
    [isPartitionedBySensor, unit]
  );

  const legendAvailableWidth = Math.max(200, chartWidth - PLOT_LEFT - PLOT_RIGHT);

  const fitLegendLabel = useCallback(
    (name) => {
      const { head, tail } = seriesLabelParts(name);
      const maxWidth = Math.min(LEGEND_MAX_LABEL_WIDTH, legendAvailableWidth - LEGEND_ITEM_OVERHEAD);
      if (measureLegendLabel(head + tail) <= maxWidth) {
        return head + tail;
      }
      // Longest head prefix that fits alongside the ellipsis and tail.
      let low = 0;
      let high = head.length;
      while (low < high) {
        const mid = Math.ceil((low + high) / 2);
        if (measureLegendLabel(`${head.slice(0, mid)}…${tail}`) <= maxWidth) {
          low = mid;
        } else {
          high = mid - 1;
        }
      }
      return `${head.slice(0, low)}…${tail}`;
    },
    [legendAvailableWidth, measureLegendLabel, seriesLabelParts]
  );

  // A unit controls all its lines. A line style controls that measurement or setting across units.
  const grouped = !isPartitionedBySensor && Object.keys(overlays).length > 0;
  const legendItems = useMemo(() => {
    const items = new Map();
    const lines = new Map();
    if (grouped) lines.set(PRIMARY_SERIES_KEY, { name: seriesLabel });
    for (const name of names) {
      const series = seriesMap[name];
      if (series.constant) {
        lines.set(name, { name: series.label, dash: series.dash });
        continue;
      }
      const key = grouped ? series.unitName ?? name : name;
      if (!items.has(key)) {
        items.set(key, {
          name: fitLegendLabel(key),
          symbol: { fill: chartTheme.seriesColor(series.color), type: !grouped && series.segments ? "diamond" : "circle" },
        });
      }
      if (grouped && series.path) {
        lines.set(series.path, { name: series.label, dash: series.dash });
      }
    }
    for (const [path, line] of lines) {
      items.set(path, {
        ...line, line: true,
        symbol: { stroke: chartTheme.legendSwatchStroke, size: 14 },
      });
    }
    return Array.from(items, ([originalName, item]) => {
      if (!hiddenSeries.has(originalName)) return { ...item, originalName };
      return {
        ...item, originalName, labels: { opacity: 0.45 },
        symbol: { ...item.symbol, fill: chartTheme.surface, opacity: item.line ? 0.4 : 1 },
      };
    });
  }, [chartTheme, fitLegendLabel, grouped, hiddenSeries, names, seriesLabel, seriesMap]);

  const legendLayout = useMemo(() => {
    if (!legendItems.length) {
      return { itemsPerRow: 1, rows: 0 };
    }
    const itemWidths = legendItems.map((item) => measureLegendLabel(item.name) + LEGEND_ITEM_OVERHEAD + (item.line ? 10 : 0));
    // Item i sits in column i % itemsPerRow, and each column is as wide as its widest item.
    const fits = (itemsPerRow) => {
      const columnWidths = new Array(itemsPerRow).fill(0);
      itemWidths.forEach((width, i) => {
        const column = i % itemsPerRow;
        columnWidths[column] = Math.max(columnWidths[column], width);
      });
      return columnWidths.reduce((sum, width) => sum + width, 0) <= legendAvailableWidth;
    };
    let itemsPerRow = itemWidths.length;
    while (itemsPerRow > 1 && !fits(itemsPerRow)) {
      itemsPerRow -= 1;
    }
    // Spread items evenly over the rows needed (5 + 5 rather than 9 + 1).
    const rows = Math.ceil(itemWidths.length / itemsPerRow);
    const balanced = Math.ceil(itemWidths.length / rows);
    if (fits(balanced)) {
      itemsPerRow = balanced;
    }
    return { itemsPerRow, rows };
  }, [legendAvailableWidth, legendItems, measureLegendLabel]);

  useLayoutEffect(() => {
    const node = chartContainerRef.current;
    if (!node) {
      return undefined;
    }

    const updateWidth = () => {
      const nextWidth = Math.max(240, node.clientWidth || 600);
      setChartWidth(nextWidth);
    };

    updateWidth();
    const resizeObserver = new ResizeObserver(updateWidth);
    resizeObserver.observe(node);
    window.addEventListener("resize", updateWidth);

    return () => {
      resizeObserver.disconnect();
      window.removeEventListener("resize", updateWidth);
    };
  }, []);

  const selectVictoryLines = useCallback(
    (name) => {
      const series = seriesMap?.[name];
      if (!series) {
        return null;
      }

      const seriesColor = series.constant ? chartTheme.legendSwatchStroke : chartTheme.seriesColor(series.color);
      // Hovering a legend entry fades the other series so one line stands out among many.
      const highlighted = hiddenSeries.has(hoveredSeries) ? null : hoveredSeries;
      const unitKey = grouped ? series.unitName ?? name : name;
      const lineKey = grouped && !series.constant ? series.path ?? PRIMARY_SERIES_KEY : null;
      const opacity = highlighted && highlighted !== unitKey && highlighted !== lineKey ? 0.2 : 1;
      let marker = null;
      if (!overlays[name] && (interpolation === "none" || series.data.length === 1)) {
        marker = (
          <VictoryScatter
            size={4}
            symbol={getSensorStyle(name).symbol}
            key={`line-${name}${chartKey}`}
            name={name}
            style={{
              data: {
                fill: seriesColor,
                opacity,
              },
            }}
          />
        );
      } else {
        marker = (
          <VictoryLine
            {...(series.constant && { dataComponent: <ReferenceLine /> })}
            interpolation={series.unitName ? "stepAfter" : interpolation}
            key={`line-${name}${chartKey}`}
            name={name}
            style={{
              labels: { fill: seriesColor },
              data: {
                stroke: seriesColor,
                strokeWidth: highlighted === name ? 3 : 2,
                strokeDasharray: overlays[name] ? series.dash : getSensorStyle(name).dash,
                opacity,
              },
              parent: { border: `1px solid ${uiColors.border}` },
            }}
          />
        );
      }

      const isHidden = hiddenSeries.has(unitKey) || hiddenSeries.has(lineKey);
      const segments = series.segments ?? [series.data];
      return segments.map((data, index) => (
        <VictoryGroup
          key={`${chartKey}-${name}-${index}`}
          data={isHidden ? [] : data}
        >
          {marker}
        </VictoryGroup>
      ));
    },
    [
      chartTheme,
      getSensorStyle,
      grouped,
      chartKey,
      hiddenSeries,
      hoveredSeries,
      interpolation,
      overlays,
      seriesMap,
    ]
  );

  const legendEvents = useMemo(() => {
    const eventHandlers = {
      onClick: (_, legendProps) => {
        const seriesName = legendProps.datum.originalName;
        setHiddenSeries((prevHidden) => {
          const next = new Set(prevHidden);
          if (next.has(seriesName)) {
            next.delete(seriesName);
          } else {
            next.add(seriesName);
          }
          return next;
        });
        return [];
      },
      onMouseOver: (_, legendProps) => {
        setHoveredSeries(legendProps.datum.originalName);
        return [];
      },
      onMouseOut: () => {
        setHoveredSeries(null);
        return [];
      },
    };
    // Both the swatch and its label toggle and highlight the series.
    return ["data", "labels"].map((target) => ({ childName: "legend", target, eventHandlers }));
  }, []);

  const triggerDataUrlDownload = useCallback((dataUrl, filename) => {
    const link = document.createElement("a");
    link.href = dataUrl;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  }, []);

  const getDownloadFilename = useCallback(
    (extension) => {
      const slugify = (value) =>
        value
          .toString()
          .trim()
          .toLowerCase()
          .replace(/[^a-z0-9]+/g, "-")
          .replace(/^-+|-+$/g, "");

      const raw = title || chartKey || "chart";
      const safeName = slugify(raw) || "chart";
      const experimentSegment = experiment ? slugify(experiment) : null;
      const timestampSegment = dayjs().utc().format("YYYYMMDD-HHmmss");
      const filenameParts = [safeName];
      if (experimentSegment) {
        filenameParts.push(experimentSegment);
      }
      filenameParts.push(timestampSegment);
      return `${filenameParts.join("-")}.${extension}`;
    },
    [chartKey, experiment, title]
  );

  const addWatermarkToSvg = useCallback((svgElement, width, height) => {
    const watermark = document.createElementNS("http://www.w3.org/2000/svg", "text");
    watermark.textContent = "Prepared via Pioreactor";
    watermark.setAttribute("x", `${width - 8}`);
    watermark.setAttribute("y", `${height - 8}`);
    watermark.setAttribute("text-anchor", "end");
    watermark.setAttribute("fill", "#90a4ae");
    watermark.setAttribute("font-size", "10");
    watermark.setAttribute("font-family", "Helvetica Neue, Helvetica, Arial, sans-serif");
    svgElement.appendChild(watermark);
  }, []);

  const exportChart = useCallback(
    (format) => {
      const container = chartContainerRef.current;
      if (!container) {
        return;
      }

      const svgElement = container.querySelector("svg");
      if (!svgElement) {
        return;
      }

      const clonedSvg = cloneChartSvg(svgElement, chartTheme.surface);
      clonedSvg.setAttribute("xmlns", "http://www.w3.org/2000/svg");
      clonedSvg.setAttribute("xmlns:xlink", "http://www.w3.org/1999/xlink");

      const styleNode = document.createElement("style");
      styleNode.setAttribute("type", "text/css");
      styleNode.innerHTML = "* { font-family: 'Helvetica Neue', Helvetica, Arial, sans-serif !important; }";
      clonedSvg.insertBefore(styleNode, clonedSvg.firstChild);

      const width = Number(clonedSvg.getAttribute("width")) || svgElement.clientWidth || 600;
      const height = Number(clonedSvg.getAttribute("height")) || svgElement.clientHeight || 400;
      clonedSvg.setAttribute("width", `${width}`);
      clonedSvg.setAttribute("height", `${height}`);
      addWatermarkToSvg(clonedSvg, width, height);

      const serializer = new XMLSerializer();
      const serializedSvg = serializer.serializeToString(clonedSvg);
      const svgWithHeader = `<?xml version="1.0" encoding="utf-8"?>\n${serializedSvg}`;
      const svgBlob = new Blob([svgWithHeader], { type: "image/svg+xml;charset=utf-8" });

      if (format === "svg") {
        downloadBlob(svgBlob, getDownloadFilename("svg"));
        return;
      }

      if (format !== "png") {
        return;
      }

      const scaleFactor = 2;

      const url = URL.createObjectURL(svgBlob);
      const image = new Image();
      image.crossOrigin = "anonymous";
      image.onload = () => {
        const canvas = document.createElement("canvas");
        canvas.width = width * scaleFactor;
        canvas.height = height * scaleFactor;
        const context = canvas.getContext("2d");
        if (!context) {
          URL.revokeObjectURL(url);
          return;
        }
        context.scale(scaleFactor, scaleFactor);
        context.fillStyle = chartTheme.surface;
        context.fillRect(0, 0, width, height);
        context.drawImage(image, 0, 0, width, height);
        const dataUrl = canvas.toDataURL("image/png", 1.0);
        triggerDataUrlDownload(dataUrl, getDownloadFilename(format));
        URL.revokeObjectURL(url);
      };
      image.onerror = () => {
        URL.revokeObjectURL(url);
      };
      image.src = url;
    },
    [chartTheme, addWatermarkToSvg, getDownloadFilename, triggerDataUrlDownload]
  );

  const handleOpenExportMenu = useCallback((event) => {
    setExportAnchorEl(event.currentTarget);
  }, []);

  const handleCloseExportMenu = useCallback(() => {
    setExportAnchorEl(null);
  }, []);

  const handleDownloadSelection = useCallback(
    (format) => {
      setExportAnchorEl(null);
      exportChart(format);
    },
    [exportChart]
  );

  const flushPendingPoints = useEffectEvent(() => {
    const pending = pendingPointsRef.current;
    if (pending.size === 0) {
      return;
    }
    pendingPointsRef.current = new Map();

    const lookbackHours = Number(lookback);
    const nowMs = Date.now();
    // A lookback of 0 ("Now") keeps every live point that arrives while the chart is open.
    let cutoff = -Infinity;
    if (Number.isFinite(lookbackHours) && lookbackHours > 0) {
      cutoff = byDuration
        ? (nowMs - experimentStartMs) / MS_PER_HOUR - lookbackHours
        : nowMs - lookbackHours * MS_PER_HOUR;
    }
    const maxPoints = downSample ? 2 * DOWNSAMPLED_TARGET_POINTS : Infinity;
    const colorsByName = new Map(
      Array.from(pending.keys(), (name) => [name, getUnitColor(name)])
    );

    setMeasurements((prevMap) => {
      const nextMap = { ...prevMap };
      for (const [name, points] of pending) {
        const existingSeries = prevMap[name];
        const data = existingSeries ? existingSeries.data.concat(points) : points;
        nextMap[name] = {
          name,
          color: colorsByName.get(name),
          ...existingSeries,
          data: thinSeriesData(dropPointsBefore(data, cutoff), maxPoints),
        };
      }
      return nextMap;
    });
  });

  const onMessage = useEffectEvent((incomingTopic, message, packet) => {
    if (!experiment || waitingForHistory) {
      return;
    }
    if (packet.retain) {
      return;
    }
    if (!message || !incomingTopic) {
      return;
    }

    const payloadString = message.toString();
    if (!payloadString) {
      return;
    }

    let timestampMs;
    let yValue;
    try {
      if (payloadKey) {
        const payload = JSON.parse(payloadString);
        if (!Object.prototype.hasOwnProperty.call(payload, payloadKey)) {
          throw new Error(`Payload key '${payloadKey}' not found in the message.`);
        }
        timestampMs = dayjs.utc(payload.timestamp).valueOf();
        yValue = parseFloat(payload[payloadKey]);
      } else {
        yValue = parseFloat(payloadString);
        timestampMs = Date.now();
      }
    } catch (error) {
      return;
    }

    const xValue = byDuration
      ? Math.round(((timestampMs - experimentStartMs) / MS_PER_HOUR) * 1e3) / 1e3
      : timestampMs;

    const baseUnit = incomingTopic.split("/")[1];
    const channel = incomingTopic
      .split("/")[4]
      .replace("raw_od", "")
      .replace("od", "");
    const parsedUnit = isPartitionedBySensor
      ? mapPartitionedSeriesName(`${baseUnit}-${channel}`)
      : baseUnit;

    if (!parsedUnit) {
      return;
    }

    if (unit) {
      if (!shouldIncludeUnit(parsedUnit)) {
        return;
      }
    }

    const pendingPoints = pendingPointsRef.current.get(parsedUnit);
    if (pendingPoints) {
      pendingPoints.push({ x: xValue, y: yValue });
    } else {
      pendingPointsRef.current.set(parsedUnit, [{ x: xValue, y: yValue }]);
    }

    if (flushTimerRef.current === null) {
      flushTimerRef.current = setTimeout(
        () => {
          flushTimerRef.current = null;
          flushPendingPoints();
        },
        document.hidden ? HIDDEN_LIVE_FLUSH_INTERVAL_MS : LIVE_FLUSH_INTERVAL_MS
      );
    }
  });

  useEffect(() => {
    const handleVisibilityChange = () => {
      if (document.hidden || flushTimerRef.current === null) {
        return;
      }
      clearTimeout(flushTimerRef.current);
      flushTimerRef.current = null;
      flushPendingPoints();
    };

    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      document.removeEventListener("visibilitychange", handleVisibilityChange);
      clearTimeout(flushTimerRef.current);
      flushTimerRef.current = null;
    };
  }, []);

  useEffect(() => {
    if (!experiment) {
      return undefined;
    }
    if (lookback === 0) {
      // Start a fresh live series if the experiment's time zero or chart settings change.
      pendingPointsRef.current.clear();
      setMeasurements(EMPTY_SERIES);
      return undefined;
    }
    const controller = new AbortController();

    // Keep x values as numbers: a dayjs object per point is far heavier to retain.
    let transformX;
    if (byDuration) {
      transformX = (x) =>
        Math.round(((dayjs.utc(x).valueOf() - experimentStartMs) / MS_PER_HOUR) * 1e3) / 1e3;
    } else {
      transformX = (x) => dayjs.utc(x).valueOf();
    }

    async function getHistoricalDataFromServer() {
      try {
        const response = await fetch(historyRequest.url, { signal: controller.signal });
        if (!response.ok) {
          throw new Error(`Chart history request failed (${response.status})`);
        }
        const data = await response.json();
        if (controller.signal.aborted) {
          return;
        }
        const initialSeriesMap = {};
        for (const [index, unitName] of data["series"].entries()) {
          const mappedUnitName = mapPartitionedSeriesName(unitName);
          if (!mappedUnitName) {
            continue;
          }
          if (!shouldIncludeUnit(mappedUnitName)) {
            continue;
          }
          if (data["data"][index].length > 0) {
            initialSeriesMap[mappedUnitName] = {
              data: data["data"][index].map((item) => ({
                y: item.y,
                x: transformX(item.x),
              })),
              name: mappedUnitName,
              color: getUnitColor(mappedUnitName),
            };
          }
        }
        pendingPointsRef.current = new Map();
        setMeasurements(initialSeriesMap);
        setHistoryResult({ request: historyRequest, succeeded: true });
      } catch (error) {
        if (controller.signal.aborted) {
          return;
        }
        console.log(error);
        setHistoryResult({ request: historyRequest, succeeded: false });
      }
    }

    let cancelQueued;
    if (scheduleHistory) {
      cancelQueued = scheduleHistory(chartContainerRef.current, getHistoricalDataFromServer);
    } else {
      getHistoricalDataFromServer();
    }
    return () => {
      cancelQueued?.();
      controller.abort();
    };
  }, [byDuration, experiment, experimentStartMs, historyRequest, lookback, mapPartitionedSeriesName, shouldIncludeUnit, scheduleHistory]);

  useEffect(() => {
    if (!client || !isLiveChart) {
      return undefined;
    }
    const topicPaths = topics.map(
      (topicName) => `pioreactor/${unit || "+"}/${experiment}/${topicName}`,
    );
    // Charts can share a topic, and each topic keeps one handler per key.
    const subscriptionKey = `Chart-${chartKey}`;
    topicPaths.forEach((topicPath) => {
      subscribeToTopic(topicPath, onMessage, subscriptionKey);
    });
    return () => {
      topicPaths.forEach((topicPath) => {
        unsubscribeFromTopic(topicPath, subscriptionKey);
      });
    };
  }, [chartKey, client, experiment, isLiveChart, subscribeToTopic, topics, unit, unsubscribeFromTopic]);

  const exportMenuOpen = Boolean(exportAnchorEl);
  const chartStateKey = names.join("-");

  const legendHeight = legendLayout.rows * LEGEND_ROW_HEIGHT;
  const legendBottomPadding = AXIS_LABEL_SPACE + legendHeight;
  const chartHeight = LEGEND_Y + legendHeight;

  return (
    <Box ref={chartContainerRef} sx={{ position: "relative" }}>
      <VictoryChart
        key={chartStateKey}
        style={{ parent: { width: "100%" } }}
        title={title}
        domainPadding={10}
        padding={{ left: PLOT_LEFT, right: PLOT_RIGHT, bottom: legendBottomPadding, top: PLOT_TOP }}
        events={legendEvents}
        height={chartHeight}
        width={chartWidth}
        scale={{ x: byDuration ? "linear" : "time" }}
        theme={chartTheme.theme}
        containerComponent={
          <ChartContainer
            zoomDimension={"x"}
            responsive={true}
            voronoiBlacklist={["parent"]}
            // Stop the tooltip just above the legend, so hovering legend entries doesn't show it.
            voronoiPadding={{ top: 5, left: 5, right: 5, bottom: legendHeight + 5 }}
            labels={createToolTip}
            labelComponent={
              <VictoryTooltip
                style={{ fill: chartTheme.text }}
                cornerRadius={0}
                flyoutStyle={{
                  fill: chartTheme.surface,
                  stroke: "#90a4ae",
                  strokeWidth: 1.5,
                }}
              />
            }
          />
        }
      >
        <VictoryLabel
          text={title}
          x={chartWidth / 2}
          y={30}
          textAnchor="middle"
          style={{
            fontSize: 16,
            fontFamily: "inherit",
            fill: chartTheme.text,
          }}
        />
        <VictoryAxis
          style={{
            tickLabels: {
              fontSize: 14,
              padding: 5,
              fontFamily: "inherit",
              fill: chartTheme.text,
            },
          }}
          offsetY={legendBottomPadding}
          label={byDuration ? "Hours" : "Time"}
          orientation="bottom"
          fixLabelOverlap={true}
          axisLabelComponent={
            <VictoryLabel
              dy={-15}
              x={chartWidth - 12}
              textAnchor="end"
              style={{
                fontSize: 12,
                fontFamily: "inherit",
                fill: chartTheme.axisLabel,
              }}
            />
          }
        />
        <VictoryAxis
          crossAxis={false}
          dependentAxis
          domain={allowZoom ? null : yAxisDomain}
          tickFormat={(t) => `${t.toFixed(fixedDecimals)}`}
          label={yAxisLabel}
          axisLabelComponent={
            <VictoryLabel
              dy={-41}
              style={{
                fontSize: 15,
                padding: 10,
                fontFamily: "inherit",
                fill: chartTheme.text,
              }}
            />
          }
          style={{
            tickLabels: {
              fontSize: 14,
              padding: 5,
              fontFamily: "inherit",
              fill: chartTheme.text,
            },
          }}
        />
        <VictoryLegend
          x={PLOT_LEFT}
          y={LEGEND_Y}
          // victory-legend reads titleComponent.props directly; React 19 drops its defaultProps here.
          titleComponent={<VictoryLabel />}
          symbolSpacer={LEGEND_SYMBOL_SPACER}
          itemsPerRow={legendLayout.itemsPerRow}
          name="legend"
          dataComponent={<LegendSymbol />}
          orientation="horizontal"
          gutter={LEGEND_GUTTER}
          rowGutter={LEGEND_ROW_GUTTER}
          style={{
            labels: { fontSize: LEGEND_FONT_SIZE, cursor: "pointer" },
            data: { stroke: chartTheme.legendSwatchStroke, strokeWidth: 0.5, size: LEGEND_SYMBOL_SIZE, cursor: "pointer" },
          }}
          data={legendItems}
          width={chartWidth}
        />
        {names.flatMap(selectVictoryLines)}
      </VictoryChart>
      {experiment && waitingForHistory && (
        // Queued charts can wait behind visible ones, so show that their history is still coming.
        <Box
          sx={{
            position: "absolute",
            inset: 0,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            pointerEvents: "none",
          }}
        >
          <CircularProgress size={24} aria-label={`Loading ${title || "chart"}`} />
        </Box>
      )}
      {showEmptyTimeRangeMessage && (
        <Box
          role="status"
          sx={{
            position: "absolute",
            top: PLOT_TOP,
            left: PLOT_LEFT,
            right: PLOT_RIGHT,
            height: PLOT_HEIGHT,
            display: "grid",
            placeItems: "center",
            pointerEvents: "none",
          }}
        >
          {emptyTimeRange && (
            <EmptyState>
              <Box component="span" sx={{ bgcolor: "background.paper", px: 0.5 }}>
                No data in this time range
              </Box>
            </EmptyState>
          )}
        </Box>
      )}
      <Tooltip title="Download chart" describeChild>
        <IconButton
          aria-label={`download-${chartKey}`}
          size="small"
          onClick={handleOpenExportMenu}
          sx={{
            position: "absolute",
            bottom: 8,
            right: 8,
            backgroundColor: uiColors.chartControl,
            zIndex: 2,
          }}
        >
          <DownloadIcon fontSize="small" />
        </IconButton>
      </Tooltip>
      <Menu
        anchorEl={exportAnchorEl}
        open={exportMenuOpen}
        onClose={handleCloseExportMenu}
        anchorOrigin={{ horizontal: "right", vertical: "top" }}
        transformOrigin={{ horizontal: "right", vertical: "bottom" }}
      >
        <MenuItem onClick={() => handleDownloadSelection("png")}>
          Download PNG
        </MenuItem>
        <MenuItem onClick={() => handleDownloadSelection("svg")}>
          Download SVG
        </MenuItem>
      </Menu>
    </Box>
  );
}

export default Chart;
