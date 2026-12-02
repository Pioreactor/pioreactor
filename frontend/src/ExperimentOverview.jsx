import { createChartHistoryQueue } from "./utils/chartHistoryQueue";
import useDocumentTitle from "./hooks/useDocumentTitle";
import { useState, useEffect, useMemo, Fragment } from 'react';

import Grid from "@mui/material/Grid";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import EmptyState from "./components/EmptyState";
import LogTable from "./components/LogTable";
import ExperimentSummary from "./components/ExperimentSummary";
import Chart from "./components/Chart";
import ChartPreferencesControl from "./components/ChartPreferencesControl";
import MediaCard from "./components/MediaCard";
import {RunningProfilesContainer} from "./Profiles";
import { RunningProfilesProvider} from './providers/RunningProfilesContext';
import { getConfig, getRelabelMap } from "./utils/config";
import { createUnitColorMap } from "./utils/color";
import { byUnit, sortNatural } from "./utils/naturalSort";
import Card from "@mui/material/Card";
import useMediaQuery from "@mui/material/useMediaQuery";
import { useTheme } from "@mui/material/styles";
import { useMQTT } from './providers/MQTTContext';
import { useExperiment } from './providers/ExperimentContext';
import ChartControlsRow from "./components/ChartControlsRow";
import useExperimentChartPreferences from "./hooks/useExperimentChartPreferences";
import { experimentPathSegment } from "./utils/url";

const EMPTY_UNIT_NAMES = [];

function useExperimentUnitNames(experiment, endpoint) {
  const [result, setResult] = useState(null);

  useEffect(() => {
    if (!experiment) return;
    const controller = new AbortController();
    const { signal } = controller;

    async function load() {
      try {
        const response = await fetch(`/api/experiments/${experimentPathSegment(experiment)}/${endpoint}`, { signal });
        if (!response.ok) throw new Error(response.statusText);
        const units = await response.json();
        if (!signal.aborted) setResult({ experiment, unitNames: sortNatural(units.map(byUnit)) });
      } catch (error) {
        if (!signal.aborted) {
          console.error(`Failed to fetch ${endpoint}:`, error);
          setResult({ experiment, error: true });
        }
      }
    }

    load();
    return () => controller.abort();
  }, [experiment, endpoint]);

  return result?.experiment === experiment ? result : null;
}

function evaluateChartLookback(timeWindow, lookbackExpression) {
  if (timeWindow >= 0) {
    return timeWindow;
  }
  if (!lookbackExpression) {
    return 10000;
  }
  // Chart descriptors provide legacy JavaScript expressions for lookback values.
  return eval(lookbackExpression);
}

function evaluateChartTransformation(transformation) {
  // Chart descriptors provide legacy JavaScript functions for y-axis transformations.
  return eval(transformation || "(y) => y");
}


function Charts(props) {
  const scheduleHistory = useMemo(createChartHistoryQueue, []);
  const config = props.config
  const { client, subscribeToTopic, unsubscribeFromTopic } = useMQTT();
  const experiment = props.experimentMetadata.experiment;
  const descriptorsByKey = new Map(
    props.chartPreferences.descriptors.map((descriptor) => [descriptor.chart_key, descriptor]),
  );
  const charts = props.chartPreferences.selectedChartKeys
    .map((chartKey) => descriptorsByKey.get(chartKey))
    .filter(Boolean);

  if (props.chartPreferences.isLoading) {
    return <CircularProgress aria-label="Loading charts" size={24} />;
  }

  if (props.chartPreferences.error) {
    return (
      <Alert
        severity="error"
        action={<Button onClick={() => props.chartPreferences.refresh()}>Retry</Button>}
      >
        {props.chartPreferences.error}
      </Alert>
    );
  }

  if (charts.length === 0) {
    return (
      <EmptyState>
        No charts are selected for this page. Use the settings to add one.
      </EmptyState>
    );
  }


  return (
    <Fragment>
      {charts.map((chart) => {
        const chart_key = chart.chart_key;
        return (
          <Fragment key={`grid-chart-${chart_key}`}>
            <Grid size={12}>
              <Card sx={{ maxHeight: "100%"}}>
                <Chart
                  // Charts keep the colors they resolve when history loads, so new choices remount them.
                  key={`chart-${chart_key}-${experiment}-all-${props.timeWindow}-${props.timeScale}-${props.unitColorsKey}`}
                  scheduleHistory={scheduleHistory}
                  showEmptyTimeRangeMessage
                  chartKey={chart_key}
                  config={config}
                  dataSource={chart.data_source}
                  title={chart.title}
                  topic={chart.mqtt_topic}
                  payloadKey={chart.payload_key}
                  yAxisLabel={chart.y_axis_label}
                  experiment={experiment}
                  experimentStartTime={props.experimentMetadata.started_at}
                  downSample={chart.down_sample}
                  interpolation={chart.interpolation || "stepAfter"}
                  yAxisDomain={chart.y_axis_domain ? chart.y_axis_domain : null}
                  lookback={evaluateChartLookback(props.timeWindow, chart.lookback)}
                  fixedDecimals={chart.fixed_decimals}
                  relabelMap={props.relabelMap}
                  yTransformation={evaluateChartTransformation(chart.y_transformation)}
                  dataSourceColumn={chart.data_source_column}
                  isPartitionedBySensor={["raw_optical_density", 'optical_density'].includes(chart_key)}
                  isLiveChart={true}
                  byDuration={props.timeScale === "hours"}
                  client={client}
                  subscribeToTopic={subscribeToTopic}
                  unsubscribeFromTopic={unsubscribeFromTopic}
                  unitsColorMap={props.unitsColorMap}
                />
              </Card>
            </Grid>
          </Fragment>
        );
      })}
    </Fragment>
  );}


function Overview(props) {

  const {experimentMetadata, updateExperiment} = useExperiment()
  const [config, setConfig] = useState({})
  const [configReady, setConfigReady] = useState(false)
  const [relabelMap, setRelabelMap] = useState({})

  const initialTimeScale = localStorage.getItem('timeScale') || config['ui.overview.settings']?.['time_display_mode'] || 'hours';
  const initialTimeWindow = parseInt(localStorage.getItem('timeWindow')) >= 0 ? parseInt(localStorage.getItem('timeWindow')) :  1000000;
  const [timeScale, setTimeScale] = useState(initialTimeScale);
  const [timeWindow, setTimeWindow] = useState(initialTimeWindow);
  const workers = useExperimentUnitNames(experimentMetadata.experiment, "workers");
  const assignmentHistory = useExperimentUnitNames(experimentMetadata.experiment, "historical_worker_assignments");
  const theme = useTheme();
  const isTwoColumn = useMediaQuery(theme.breakpoints.up("lg"), { noSsr: true })
  const cardsConfig = config['ui.overview.cards'] || {};
  const chartPreferences = useExperimentChartPreferences({
    chartPage: "overview",
    config,
    configReady,
    experiment: experimentMetadata.experiment,
  });
  const unitNames = workers?.unitNames ?? EMPTY_UNIT_NAMES;
  const historicalUnitNames = assignmentHistory?.unitNames ?? EMPTY_UNIT_NAMES;
  // Current units first, so unassigned ones don't shift their colors.
  const colorUnitNames = useMemo(
    () => [...unitNames, ...historicalUnitNames.filter((unit) => !unitNames.includes(unit))],
    [unitNames, historicalUnitNames],
  )
  const colorChoiceUnitNames = useMemo(() => sortNatural(colorUnitNames), [colorUnitNames])
  // Seed colors in the server's sorted worker order so they don't depend on which chart's history loads first.
  const unitsColorMap = useMemo(
    () => createUnitColorMap(colorUnitNames, chartPreferences.unitColors),
    [colorUnitNames, chartPreferences.unitColors],
  )
  const unitColorsKey = JSON.stringify(chartPreferences.unitColors)


  useDocumentTitle(props.title);

  useEffect(() => {
    getConfig(setConfig).finally(() => setConfigReady(true))
  }, []);

  useEffect(() => {
    if (!experimentMetadata.experiment) {
      return;
    }

    getRelabelMap(setRelabelMap, experimentMetadata.experiment)
  }, [experimentMetadata.experiment])

  const showAssignmentAlert = workers?.unitNames?.length === 0;

  const chartControls = (
    <ChartControlsRow
      timeWindow={timeWindow}
      setTimeWindow={setTimeWindow}
      timeScale={timeScale}
      setTimeScale={setTimeScale}
      settingsControl={
        <ChartPreferencesControl
          chartPageLabel="Overview"
          chartPreferences={chartPreferences}
          experiment={experimentMetadata.experiment}
          relabelMap={relabelMap}
          units={colorChoiceUnitNames}
        />
      }
    />
  )

  return (
    <Fragment>
      <Grid container spacing={2} sx={{ justifyContent: "space-between" }}>
        <Grid
          size={{
            xs: 12,
            md: 12
          }}>
          <ExperimentSummary experimentMetadata={experimentMetadata} updateExperiment={updateExperiment} showAssignmentAlert={showAssignmentAlert}/>
        </Grid>


        {!isTwoColumn && <Grid size={12}>{chartControls}</Grid>}

        <Grid
          container
          spacing={2}
          sx={{height: "100%",  justifyContent: "flex-start" }}
          size={{
            xs: 12,
            lg: 7
          }}>
          {/* Charts keep the colors they resolve when history loads, so wait for the seeded map. */}
          {workers && assignmentHistory
            ? <Charts chartPreferences={chartPreferences} unitsColorMap={unitsColorMap} unitColorsKey={unitColorsKey} config={config} timeScale={timeScale} timeWindow={timeWindow} experimentMetadata={experimentMetadata} relabelMap={relabelMap}/>
            : <CircularProgress aria-label="Loading charts" size={24} />}
        </Grid>

        <Grid
          container
          spacing={1}
          sx={{height: "100%",  justifyContent: "flex-end" }}
          size={{
            xs: 12,
            lg: 5
          }}>

          {isTwoColumn && <Grid size={12}>{chartControls}</Grid>}

          {( cardsConfig['dosings'] === "1") &&
            <Grid size={12}>
              <MediaCard
                key={experimentMetadata.experiment}
                experiment={experimentMetadata.experiment}
                startedAt={experimentMetadata.started_at}
                relabelMap={relabelMap}
                assignmentHistory={assignmentHistory}
              />
            </Grid>
          }

        {( cardsConfig['profiles'] === "1") &&
        <Grid size={12}>
          <RunningProfilesProvider experiment={experimentMetadata.experiment}>
            <RunningProfilesContainer/>
          </RunningProfilesProvider>
        </Grid>
       }

        {( cardsConfig['event_logs'] === "1") &&
          <Grid size={12}>
            <LogTable units={unitNames} byDuration={timeScale==="hours"} experimentStartTime={experimentMetadata.started_at} experiment={experimentMetadata.experiment} config={config} relabelMap={relabelMap}/>
          </Grid>
        }
        </Grid>

      </Grid>
    </Fragment>
  );
}
export default Overview;
