import { getIndicatorDotColor, getIndicatorLabel } from "./utils/unitStatus";
import useDocumentTitle from "./hooks/useDocumentTitle";
import PageHeader from "./components/PageHeader";
import { uiColors } from "./theme/colors";
import React, {useState, useEffect, useCallback} from "react";
import Dialog from '@mui/material/Dialog';
import DialogTitle from '@mui/material/DialogTitle';
import DialogContent from '@mui/material/DialogContent';
import Grid from '@mui/material/Grid';
import Card from '@mui/material/Card';
import CardActions from '@mui/material/CardActions';
import CardContent from '@mui/material/CardContent';
import MenuItem from '@mui/material/MenuItem';
import ListSubheader from '@mui/material/ListSubheader';
import Select from '@mui/material/Select';
import InputLabel from '@mui/material/InputLabel';
import Chip from '@mui/material/Chip';
import Typography from '@mui/material/Typography';
import { useMQTT } from './providers/MQTTContext';
import ManageInventoryMenu from './components/ManageInventoryMenu';
import Box from '@mui/material/Box';
import FormControl from '@mui/material/FormControl';
import Button from '@mui/material/Button';
import AddIcon from '@mui/icons-material/Add';
import ErrorOutlineOutlinedIcon from '@mui/icons-material/ErrorOutlineOutlined';
import IdentifyButton from "./components/IdentifyButton";
import TextField from '@mui/material/TextField';
import Tooltip from '@mui/material/Tooltip';
import CheckIcon from '@mui/icons-material/Check';
import Divider from '@mui/material/Divider';
import RemoveCircleOutlineRoundedIcon from '@mui/icons-material/RemoveCircleOutlineRounded';
import CircularProgress from '@mui/material/CircularProgress';
import { useNavigate, Link } from 'react-router';
import UnderlineSpan from "./components/UnderlineSpan";
import PioreactorIcon from "./components/PioreactorIcon";
import ManageUnitMenu from "./components/ManageUnitMenu";
import useAvailableModels from "./hooks/useAvailableModels";
import WorkerModelSelect from "./components/WorkerModelSelect";
import PioreactorIconWithModel, { modelBadgeContent } from "./components/PioreactorIconWithModel";
import { getConfig } from "./utils/config";
import { byUnit, compareNatural, sortNatural } from "./utils/naturalSort";
import { lostRed, inactiveGrey, readyGreen } from "./utils/color";
import PlayCircleOutlinedIcon from '@mui/icons-material/PlayCircleOutlined';
import ArrowForwardIcon from '@mui/icons-material/ArrowForward';
import Alert from '@mui/material/Alert';
import RefreshIcon from '@mui/icons-material/Refresh';
import WorkerSelfTest from "./components/WorkerSelfTest";
import { checkTaskCallback } from "./utils/tasks";
import { experimentPathSegment, inventoryPath } from "./utils/url";



import { useExperiment } from './providers/ExperimentContext';
import DialogCloseButton from "./components/DialogCloseButton";
import { textIcon } from "./theme";

function Header(props) {
  const leaderHostname = props.config?.["cluster.topology"]?.leader_hostname ?? null;

  return (
    <PageHeader
      title="Inventory"
      actions={(
        <>
          {leaderHostname && props.showLeaderLink && (
            <Button component={Link} to={inventoryPath(leaderHostname)}>
              <ArrowForwardIcon fontSize="small" sx={textIcon} /> View leader
            </Button>
          )}
          <AddNewPioreactor setWorkers={props.setWorkers} availableModels={props.availableModels}/>
          <Divider orientation="vertical" flexItem variant="middle"/>
          <ManageInventoryMenu showSyncClocks/>
        </>
      )}
    />
  )
}






function ipv4AddressIsValid(value) {
  const parts = value.split(".");
  return parts.length === 4 && parts.every((part) => {
    if (!/^\d+$/.test(part)) {
      return false;
    }
    const octet = Number(part);
    return octet >= 0 && octet <= 255 && String(octet) === part;
  });
}

function formatWorkerSetupErrorMessage({error, cause, remediation}) {
  return [
    "Unable to complete connection.",
    error,
    cause ? `Cause: ${cause}` : null,
    remediation ? `Remediation: ${remediation}` : null,
  ].filter(Boolean).join(" ");
}

function AddNewPioreactor({setWorkers, availableModels = []}){
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [ipv4Address, setIpv4Address] = useState("");
  const [model, setModel] = React.useState(["pioreactor_40ml", "1.5"])

  const [isError, setIsError] = useState(false)
  const [errorMsg, setErrorMsg] = useState("")

  const [isSuccess, setIsSuccess] = useState(false)
  const [successMsg, setSuccessMsg] = useState("")

  const [isRunning, setIsRunning] = useState(false)
  const [expectedPathMsg, setExpectedPathMsg] = useState("")

  // Discovery state for auto-detected workers
  const [discoveredWorkers, setDiscoveredWorkers] = useState([]);
  const [isDiscovering, setIsDiscovering] = useState(false);
  const loadDiscoveredWorkers = useCallback(() => {
    setIsDiscovering(true);
    fetch('/api/workers/discover')
      .then((res) => res.json())
      .then((data) => setDiscoveredWorkers(data))
      .catch(() => setDiscoveredWorkers([]))
      .finally(() => setIsDiscovering(false));
  }, []);

  useEffect(() => {
    if (open) {
      loadDiscoveredWorkers();
    }
  }, [open, loadDiscoveredWorkers]);

  const handleClickOpen = () => {
    setOpen(true);
  };

  const handleClose = () => {
    setOpen(false);
  };

  const handleNameChange = evt => {
    setName(evt.target.value)
  }

  const onSubmit = (event) =>{
    event.preventDefault()
    const trimmedIpv4Address = ipv4Address.trim();
    if (!name) {
      setIsError(true)
      setErrorMsg("Provide the hostname for the new Pioreactor worker")
      return
    }
    else if (!model) {
      setIsError(true)
      setErrorMsg("Provide the model for the new Pioreactor worker. You can change the model later, too.")
      return
    }
    else if (trimmedIpv4Address && !ipv4AddressIsValid(trimmedIpv4Address)) {
      setIsError(true)
      setErrorMsg("Provide a valid IPv4 address, or leave the IPv4 field blank.")
      return
    }
    setIsError(false)
    setIsSuccess(false)
    setIsRunning(true)
    setExpectedPathMsg("Setting up your new Pioreactor...")
    const requestBody = {name: name, model: model[0], version: model[1]};
    if (trimmedIpv4Address) {
      requestBody.ipv4_address = trimmedIpv4Address;
    }
    fetch('/api/workers/setup', {
        method: "POST",
        body: JSON.stringify(requestBody),
        headers: {
          'Accept': 'application/json',
          'Content-Type': 'application/json'
        },
    })
    .then(async (response) => {
        const data = await response.json()
        if (!response.ok) {
          throw new Error(formatWorkerSetupErrorMessage(data))
        }
        // Setup can take a few minutes: finding the worker, SSH, then the worker configures itself.
        await checkTaskCallback(data.result_url_path, {maxRetries: 600, delayMs: 1000})
    })
    .then(() => {
        setIsSuccess(true)
        setName("")
        setIpv4Address("")
        setWorkers((prevWorkers) => [
          ...prevWorkers,
          {
            pioreactor_unit: name,
            is_active: true,
            model_name: model[0],
            model_version: model[1],
            ipv4_address: requestBody.ipv4_address || null,
          },
        ].sort((a, b) => compareNatural(a.pioreactor_unit, b.pioreactor_unit)))
        setSuccessMsg(`Success! Rebooting ${name} now. Add another?`)
    })
    .catch((err) => {
        setIsError(true)
        setErrorMsg(err.message)
    })
    .finally(() => {
        setIsRunning(false)
        setExpectedPathMsg("")
    })
  }

  const standard = availableModels.filter(m => !(m.is_contrib) && !(m.is_legacy));
  const contrib = availableModels.filter(m => (m.is_contrib));
  const legacy = availableModels.filter(m => (m.is_legacy));
  const modelValue = `${model[0]}::${model[1]}`;
  const selectValue = availableModels.some(
    ({model_name, model_version}) => model_name === model[0] && String(model_version) === String(model[1])
  ) ? modelValue : "";
  return (
    <React.Fragment>
    <Button
      id="add-new-pioreactor-button"
      onClick={handleClickOpen}
      sx={{   mr: 0 }}
      color="primary"
    >
      <AddIcon fontSize="small" sx={textIcon}/> Add new Pioreactor
    </Button>
    <Dialog open={open} onClose={handleClose} aria-labelledby="form-dialog-title">
      <DialogTitle>
        Add a new Pioreactor to your cluster
        <DialogCloseButton onClick={handleClose} />
      </DialogTitle>
      <DialogContent>
        <p>First, follow the <a rel="noopener noreferrer" target="_blank" href="https://docs.pioreactor.com/user-guide/software-set-up#adding-additional-workers-to-your-cluster">worker setup instructions</a> to install the Pioreactor image on your new Pioreactor.</p>

        <Typography component="p">Before continuing, confirm that:</Typography>
        <ol>
          <li>The image installation is complete.</li>
          <li>The new Pioreactor is powered on, and its blue LED has blinked.</li>
        </ol>
        <Typography component="p">
          Provide the hostname used when installing the Pioreactor image and select the Pioreactor model. You can change the model later.
        </Typography>
        <Box sx={{ mt: 2, mb: 2 }}>
          <Box sx={{ display: "flex", alignItems: "center", mb: 0 }}>
            <Typography variant="subtitle1" sx={{ mr: 1 }}>Discovered available workers:</Typography>
            <Button size="small" onClick={loadDiscoveredWorkers} loading={isDiscovering}>
              <RefreshIcon fontSize="small" sx={textIcon} /> Refresh
            </Button>
          </Box>
          {isDiscovering ? (
            <CircularProgress size={20} sx={{ mt: 1 }} />
          ) : discoveredWorkers.length === 0 ? (
            <Typography variant="body2" component="p" color="textSecondary">No workers found. Discovery may not find every available Pioreactor.</Typography>
          ) : <>
              <Typography variant="body2" component="p" color="textSecondary" gutterBottom>Discovery may not find every available Pioreactor.</Typography>
              {discoveredWorkers.map((w) => (
                <Chip
                  icon={<PioreactorIcon/>}
                  key={w.pioreactor_unit}
                  label={w.pioreactor_unit}
                  onClick={() => setName(w.pioreactor_unit)}
                  sx={{ mr: 1, mb: 1 }}
                />
              ))}

            </>
        }
        </Box>
        <div>
          <TextField
            required
            size="small"
            id="new-pioreactor-name"
            label="Hostname"
            variant="outlined"
            sx={{mt: "15px", maxWidth: "195px"}}
            onChange={handleNameChange}
            value={name}
          />
          <FormControl required sx={{mt: "15px", ml: "10px", minWidth: "195px"}} variant="outlined" size="small">
            <InputLabel id="add-model-label">Pioreactor model</InputLabel>
            <Select
              labelId="add-model-label"
              value={selectValue}
              onChange={(evt) => {
                const [modelName, modelVersion] = String(evt.target.value).split('::');
                setModel([modelName, modelVersion]);
              }}
              label="Pioreactor model"
              MenuProps={{ disablePortal: true }}
              renderValue={(val) => {
                const [mn, mv] = String(val).split('::');
                const m = availableModels.find(x => x.model_name === mn && String(x.model_version) === String(mv));
                return m ? m.display_name : `${mn}, v${mv}`;
              }}
            >
              {standard.length > 0 && <ListSubheader disableSticky>Latest</ListSubheader>}
              {standard.map(({ model_name, model_version, display_name }) => (
                <MenuItem key={`${model_name}-${model_version}`} value={`${model_name}::${model_version}`}>
                  {display_name}
                </MenuItem>
              ))}
              {contrib.length > 0 && <ListSubheader disableSticky>Custom</ListSubheader>}
              {contrib.map(({ model_name, model_version, display_name }) => (
                <MenuItem key={`${model_name}-${model_version}`} value={`${model_name}::${model_version}`}>
                  {display_name}
                </MenuItem>
              ))}
              {legacy.length > 0 && <ListSubheader disableSticky>Legacy</ListSubheader>}
              {legacy.map(({ model_name, model_version, display_name }) => (
                <MenuItem key={`${model_name}-${model_version}`} value={`${model_name}::${model_version}`}>
                  {display_name}
                </MenuItem>
              ))}

            </Select>
          </FormControl>
          <TextField
            size="small"
            id="new-pioreactor-ipv4"
            label="IPv4 address (optional)"
            variant="outlined"
            sx={{mt: "15px", maxWidth: "215px"}}
            onChange={(evt) => setIpv4Address(evt.target.value)}
            value={ipv4Address}
          />

        </div>

        <Box sx={{minHeight: "60px", alignItems: "center", display: "flex"}}>
          {isError   ? <Alert severity="error">{errorMsg}</Alert> : <React.Fragment/>}
          {isRunning ? <p>{expectedPathMsg}</p> : <React.Fragment/>}
          {isSuccess ? <p><CheckIcon sx={{verticalAlign: "middle", m: "0px 3px", color: readyGreen}}/>{successMsg}</p>      : <React.Fragment/>}
        </Box>

        <Box sx={{display: "flex", justifyContent: "flex-end"}}>
          <Button
            variant="contained"
            color="primary"
            sx={{mt: "10px"}}
            onClick={onSubmit}
            type="submit"
            loading={isRunning}
            disabled={!name || !model}
          >
            <PioreactorIcon fontSize="small" sx={textIcon} /> Add new Pioreactor
          </Button>
        </Box>

      </DialogContent>
    </Dialog>
    </React.Fragment>
  );}


function WorkerCard({
  worker,
  config,
  leaderVersion,
  availableModels = [],
  experimentAssigned = null,
  onExperimentAssignmentChange = () => {},
}) {
  const unit = worker.pioreactor_unit
  const isLeader = (config['cluster.topology']?.leader_hostname === unit)
  const [isActive, setIsActive] = useState(Boolean(worker.is_active));
  const [model, setModel] = useState(worker)

  const {client, subscribeToTopic, unsubscribeFromTopic} = useMQTT();
  const [state, setState] = React.useState(null)
  const [versions, setVersions] = React.useState({})
  const [ipv4, setIpv4] = React.useState(worker.ipv4_address || null)
  const [WLANaddress, setWLANaddress] = React.useState(null)
  const [ETHAddress, setETHAddress] = React.useState(null)
  const { selectExperiment } = useExperiment();
  const navigate = useNavigate()
  const onMonitorData = (topic, message, _packet) => {
    if (!message || !topic) return;

    const setting = topic.toString().split('/').pop()
    switch (setting) {
      case "$state":
        setState(message.toString());
        break;
      case "versions":
        if (message.toString()){
          setVersions(JSON.parse(message.toString()));
        } else {
          setVersions({})
        }
        break;
      case "ipv4":
        setIpv4(message.toString());
        break;
      case "wlan_mac_address":
        setWLANaddress(message.toString());
        break;
      case "eth_mac_address":
        setETHAddress(message.toString());
        break;
      default:
        break;
    }
  }



  const indicatorDotColor = getIndicatorDotColor(state)
  const indicatorDotShadow = 2
  const indicatorLabel = getIndicatorLabel(state, isActive)


  React.useEffect(() => {
    if (!unit || !client) {
      return undefined;
    }
    const topic = `pioreactor/${unit}/$experiment/monitor/+`;
    subscribeToTopic(topic, onMonitorData, "WorkerCard");

    return () => {
      unsubscribeFromTopic(topic, "WorkerCard");
    };
  }, [unit, client, subscribeToTopic, unsubscribeFromTopic]);

  const onExperimentClick = () => {
    selectExperiment(experimentAssigned)
    navigate("/overview")
  }


  const softwareVersion = () => {
    const { app: workerVersion } = versions;

    if (!workerVersion) return "-";

    if (leaderVersion && workerVersion !== leaderVersion) {
      return (
        <UnderlineSpan title={`Not aligned with leader's version, ${leaderVersion}`}>
          {workerVersion} <ErrorOutlineOutlinedIcon fontSize="small" sx={{ verticalAlign: "middle", ml: "-5px", mb: "3px", color: lostRed }} />
        </UnderlineSpan>
      );
    }

    return workerVersion;
  };

  return (
    <Card sx={{ minWidth: 275 }}>
      <CardContent>

        <Box sx={{display: "flex", alignItems: "center", flexWrap: "wrap"}}>
          <PioreactorIconWithModel badgeContent={modelBadgeContent(model, availableModels)} color={isActive ? "inherit" : inactiveGrey} />
          <Typography sx={{
              fontSize: 20,
              color: uiColors.text,
              fontWeight: 500,
              ...(isActive ? {} : { color: inactiveGrey }),
            }}
            gutterBottom>

            {unit}

          </Typography>
          <Tooltip title={indicatorLabel} placement="right">
            <div>
              <div className="indicator-dot" style={{boxShadow: `0 0 ${indicatorDotShadow}px ${indicatorDotColor}, inset 0 0 12px  ${indicatorDotColor}`}}/>
            </div>
          </Tooltip>
          <Button component={Link} to={inventoryPath(unit)} sx={{px: 1, py: 0, mb: 1, ml: "auto"}}>
            <ArrowForwardIcon fontSize="small" sx={textIcon} /> System and hardware
          </Button>
        </Box>

        <Box sx={{display: "flex", justifyContent: "left", ml: .5}}>
          {experimentAssigned ? (
            <>
            <Typography variant="subtitle2" sx={{color: isActive ? "inherit" : inactiveGrey}}> Assigned to <Chip icon=<PlayCircleOutlinedIcon/> disabled={!isActive} size="small" label={experimentAssigned} component={Link} clickable onClick={onExperimentClick} data-experiment-name={experimentAssigned} /> </Typography>
            </>)
          : <Typography variant="subtitle2" sx={{color: isActive ? "inherit" : inactiveGrey}}> Unassigned </Typography>
        }
        </Box>

        <Divider sx={{m: "5px 0px"}}/>

        <Box component="table" sx={{borderCollapse: "separate", borderSpacing: "5px", fontSize: "0.90rem"}}>
          <Box component="tbody" sx={{color: isActive ? "inherit" : inactiveGrey}}>
          <tr>
            <Box component="td" sx={{textAlign: "left", minWidth: "120px", color: ""}}>
                Model
            </Box>
            <td >
              <WorkerModelSelect
                unit={unit}
                model={model}
                models={availableModels}
                onChange={setModel}
                inactive={!isActive}
              />
            </td>
          </tr>
          <tr>
            <Box component="td" sx={{textAlign: "left", minWidth: "120px", color: ""}}>
                Software version
            </Box>
            <td >
              <Box component="code" sx={{backgroundColor: uiColors.codeBackground, padding: "1px 4px"}}>{softwareVersion()}</Box>
            </td>
          </tr>
          <tr>
            <Box component="td" sx={{textAlign: "left", minWidth: "120px", color: ""}}>
                IPv4
            </Box>
            <td>
              <Box component="code" sx={{backgroundColor: uiColors.codeBackground, padding: "1px 4px"}}>{ipv4 || "-"}</Box>
            </td>
          </tr>
          <tr>
            <Box component="td" sx={{textAlign: "left", minWidth: "120px", color: ""}}>
                Raspberry Pi
            </Box>
            <td >
              <Box component="code" sx={{backgroundColor: uiColors.codeBackground, padding: "1px 4px"}}>{versions.rpi_machine || "-"}</Box>
            </td>
          </tr>
          <tr>
            <Box component="td" sx={{textAlign: "left", minWidth: "120px", color: ""}}>
                WLAN MAC
            </Box>
            <td>
              <Box component="code" sx={{backgroundColor: uiColors.codeBackground, padding: "1px 4px"}}>{WLANaddress || "-"}</Box>
            </td>
          </tr>
          <tr>
            <Box component="td" sx={{textAlign: "left", minWidth: "120px", color: ""}}>
                Ethernet MAC
            </Box>
            <td>
              <Box component="code" sx={{backgroundColor: uiColors.codeBackground, padding: "1px 4px"}}>{ETHAddress || "-"}</Box>
            </td>
          </tr>
          </Box>
        </Box>
        <Divider sx={{m: "5px 0px"}}/>
      </CardContent>
      <CardActions sx={{display: "flex", justifyContent: "space-between"}}>
        <Box>
          <IdentifyButton unit={unit} />
          <WorkerSelfTest unit={unit} disabled={!isActive} />
          <Unassign
            unit={unit}
            experimentAssigned={experimentAssigned}
            onAssignmentChange={(experiment) => onExperimentAssignmentChange(unit, experiment)}
          />
        </Box>
        <Box>
          <ManageUnitMenu
            unit={unit}
            isLeader={isLeader}
            isActive={isActive}
            onStatusChange={setIsActive}
            showInventoryActions
          />
        </Box>
      </CardActions>
    </Card>
)}


function Unassign({unit, experimentAssigned, onAssignmentChange}) {

  const unassignWorker = () => {
    fetch(`/api/experiments/${experimentPathSegment(experimentAssigned)}/workers/${unit}`, {method: "DELETE"})
    .then((res) => {
      if (res.ok){
        onAssignmentChange(null)
      }
    })
  };

  return (
      <Button disabled={!experimentAssigned} size="small" onClick={unassignWorker}>
        <RemoveCircleOutlineRoundedIcon fontSize="small" sx={textIcon} />Unassign
      </Button>
)}



function InventoryDisplay({
  isLoading,
  workers,
  config,
  availableModels,
  assignmentsByWorker,
  onExperimentAssignmentChange,
}){
  const [leaderVersion, setLeaderVersion] = React.useState(null)
  const {client, subscribeToTopic, unsubscribeFromTopic} = useMQTT();
  const leaderHostname = config['cluster.topology']?.leader_hostname;

  const onLeaderMonitorData = React.useCallback((topic, message, _packet) => {
    if (!message || !topic) return;

    try {
      const payload = JSON.parse(message.toString());
      setLeaderVersion(payload?.app || null);
    } catch (_error) {
      setLeaderVersion(null);
    }
  }, []);

  React.useEffect(() => {
    if (!client || !leaderHostname) {
      setLeaderVersion(null);
      return undefined;
    }

    const topic = `pioreactor/${leaderHostname}/$experiment/monitor/versions`;
    subscribeToTopic(topic, onLeaderMonitorData, "InventoryDisplay-leader-version");

    return () => {
      unsubscribeFromTopic(topic, "InventoryDisplay-leader-version");
    };
  }, [client, leaderHostname, onLeaderMonitorData, subscribeToTopic, unsubscribeFromTopic])

  return (
    <Grid container spacing={2}>
      {isLoading
        ? <Box sx={{textAlign: "center", m: 'auto', mt: "50px"}}><CircularProgress /> </Box>
        : (
          <>
            {workers.map(worker =>
              <Grid
                key={worker.pioreactor_unit}
                size={{ md: 6, xs: 12, sm: 12 }}>
                <WorkerCard
                  worker={worker}
                  config={config}
                  leaderVersion={leaderVersion}
                  availableModels={availableModels}
                  experimentAssigned={assignmentsByWorker[worker.pioreactor_unit] ?? null}
                  onExperimentAssignmentChange={onExperimentAssignmentChange}
                />
              </Grid>
            )}
            {workers.length < 4 && (
              <Grid key="add-new" size={{ md: 6, xs: 12, sm: 12 }}>
                <Card
                  variant="outlined"
                  onClick={() => document.getElementById('add-new-pioreactor-button')?.click()}
                  sx={{
                    minWidth: 275,
                    minHeight: 360,
                    border: `2px dashed ${uiColors.border}`,
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    cursor: 'pointer',
                  }}>
                  <CardContent sx={{ display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                    <PioreactorIconWithModel badgeContent={"＋"} fontSize="small" sx={textIcon} color={uiColors.textSecondary}/>
                    <Typography color="text.secondary" align="center">
                      Add new Pioreactor
                    </Typography>
                  </CardContent>
                </Card>
              </Grid>
            )}
          </>
        )}
    </Grid>
  );}



function Inventory({title}) {
  const [workers, setWorkers] = useState([]);
  const availableModels = useAvailableModels() ?? [];
  const [assignmentsByWorker, setAssignmentsByWorker] = useState({});
  const [config, setConfig] = useState({})
  const [isLoading, setIsLoading] = useState(true);
  const locallyChangedAssignments = React.useRef(new Set());

  useDocumentTitle(title);

  useEffect(() => {
    let isActive = true;

    getConfig((loadedConfig) => {
      if (isActive) {
        setConfig(loadedConfig);
      }
    });

    const fetchWorkers = async () => {
      try {
        const response = await fetch(`/api/workers`);
        if (!response.ok) {
          throw new Error(response.statusText);
        }
        const data = await response.json();
        if (isActive) {
          setWorkers(sortNatural(data, byUnit));
        }
      } catch (error) {
        console.error('Error fetching workers:', error);
      } finally {
        if (isActive) {
          setIsLoading(false);
        }
      }
    };

    const fetchAssignments = async () => {
      try {
        const response = await fetch('/api/workers/assignments');
        if (!response.ok) {
          throw new Error(response.statusText);
        }
        const data = await response.json();
        if (isActive) {
          setAssignmentsByWorker((currentAssignments) => {
            const nextAssignments = {...currentAssignments};
            for (const {pioreactor_unit: unit, experiment} of data) {
              if (!locallyChangedAssignments.current.has(unit)) {
                nextAssignments[unit] = experiment;
              }
            }
            return nextAssignments;
          });
        }
      } catch (error) {
        console.error('Error fetching worker assignments:', error);
      }
    };

    fetchWorkers();
    fetchAssignments();

    return () => {
      isActive = false;
    };
  }, []);

  const handleExperimentAssignmentChange = useCallback((unit, experiment) => {
    locallyChangedAssignments.current.add(unit);
    setAssignmentsByWorker((currentAssignments) => ({
      ...currentAssignments,
      [unit]: experiment,
    }));
  }, []);

  return (
    <>
      <Grid container spacing={2} >
        <Grid
          size={{
            md: 12,
            xs: 12
          }}>
          <Header
            setWorkers={setWorkers}
            config={config}
            availableModels={availableModels}
            showLeaderLink={!isLoading && !workers.some(worker => worker.pioreactor_unit === config["cluster.topology"]?.leader_hostname)}
          />
          <InventoryDisplay
            isLoading={isLoading}
            workers={workers}
            config={config}
            availableModels={availableModels}
            assignmentsByWorker={assignmentsByWorker}
            onExperimentAssignmentChange={handleExperimentAssignmentChange}
          />
          <Grid size={12}>
            <Box component="p" sx={{textAlign: "center", mt: "30px"}}>Learn more about <a href="https://docs.pioreactor.com/user-guide/create-cluster" target="_blank" rel="noopener noreferrer">inventory and cluster management</a>.</Box>
          </Grid>
        </Grid>
      </Grid>
    </>
  );
}


export { AddNewPioreactor, WorkerCard };
export default Inventory;
