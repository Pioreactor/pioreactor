import { experimentPathSegment } from "./utils/url";
import useDocumentTitle from "./hooks/useDocumentTitle";
import PageHeader from "./components/PageHeader";
import React from "react";
import dayjs from "dayjs";
import utc from "dayjs/plugin/utc";

import FormControl from '@mui/material/FormControl';
import Grid from "@mui/material/Grid";
import Button from "@mui/material/Button";
import Select from '@mui/material/Select';
import { Alert, Typography } from '@mui/material';
import Box from '@mui/material/Box';
import Card from '@mui/material/Card';
import Divider from '@mui/material/Divider';
import CardContent from '@mui/material/CardContent';
import FormLabel from '@mui/material/FormLabel';
import MenuItem from '@mui/material/MenuItem';
import PlayArrowIcon from '@mui/icons-material/PlayArrow';
import {DisplayProfile} from "./components/DisplayProfile"
import DisplaySourceCode from "./components/DisplaySourceCode"
import CodeIcon from '@mui/icons-material/Code';
import AddIcon from '@mui/icons-material/Add';
import MoreVertIcon from '@mui/icons-material/MoreVert';
import UploadIcon from '@mui/icons-material/Upload';
import IconButton from '@mui/material/IconButton';
import Menu from '@mui/material/Menu';
import { Table, TableBody, TableCell, TableHead, TableRow } from '@mui/material';
import { RunningProfilesProvider, useRunningProfiles } from './providers/RunningProfilesContext';

import EditIcon from '@mui/icons-material/Edit';
import { Link, useNavigate, useParams } from 'react-router';
import SelectButton from "./components/SelectButton";
import ExperimentProfileIcon from './components/ExperimentProfileIcon';
import PlayDisabledIcon from '@mui/icons-material/PlayDisabled';
import { useConfirm } from 'material-ui-confirm';
import { useExperiment } from './providers/ExperimentContext';
import ManageExperimentMenu from "./components/ManageExperimentMenu";
import CircularProgress from '@mui/material/CircularProgress';
import Chip from '@mui/material/Chip';
import { convertYamlToProfilePreview } from "./utils/experimentProfilePreview";
import { saveNewExperimentProfile } from "./utils/experimentProfiles";
import { textIcon } from "./theme";
import EmptyState from "./components/EmptyState";
import LoadingState from "./components/LoadingState";

dayjs.extend(utc);

const INITIAL_START_PROFILE_STATE = {
  error: "",
  profileFilename: "",
  dryRun: false,
};

const INITIAL_UPLOAD_STATE = {
  pending: false,
  error: "",
  code: "",
  filename: "",
};

/**
 * 1) Child component that displays the experiment profile dropdown,
 *    the “Run profile” button, etc.
 */
function RunExperimentProfilesContent({
  experiment,
  experimentProfilesAvailable,
  selectedExperimentProfile,
  selectedExperimentProfileRecord,
  viewSource,
  setViewSource,
  selectedProfileDetail,
  dryRun,
  setDryRun
}) {
  const confirm = useConfirm();
  const navigate = useNavigate();
  const { startProfile } = useRunningProfiles();
  const [menuAnchorEl, setMenuAnchorEl] = React.useState(null);
  const closeMenu = () => setMenuAnchorEl(null);

  const [startProfileState, startProfileAction, startInFlight] = React.useActionState(async () => {
    if (!selectedExperimentProfileRecord) {
      return {
        error: "",
        profileFilename: selectedExperimentProfile,
        dryRun,
      };
    }

    try {
      await startProfile(selectedExperimentProfileRecord.fullpath, experiment, dryRun);
      return {
        error: "",
        profileFilename: selectedExperimentProfile,
        dryRun,
      };
    } catch (error) {
      return {
        error: error?.message || "Unable to start experiment profile.",
        profileFilename: selectedExperimentProfile,
        dryRun,
      };
    }
  }, INITIAL_START_PROFILE_STATE);

  const visibleStartProfileError =
    startProfileState.error
    && startProfileState.profileFilename === selectedExperimentProfile
    && startProfileState.dryRun === dryRun
      ? startProfileState.error
      : "";

  const onSelectExperimentProfileChange = (e) => {
    navigate(`/experiment-profiles/${encodeURIComponent(e.target.value)}`)

  };

  const deleteProfile = () => {
    closeMenu();
    confirm({
      title: `Delete this profile?`,
      description: "This action is permanent.",
      confirmationText: "Delete",
      confirmationButtonProps: { color: "primary", variant: "contained" },
      cancellationButtonProps: { color: "secondary" },
    })
      .then(({ confirmed }) => {
        if (!confirmed) return;
        fetch(`/api/experiment_profiles/${encodeURIComponent(selectedExperimentProfile)}`, {
          method: "DELETE",
        }).then(res => {
          if (res.ok) {
            navigate(0);
          }
        })
      })
      .catch(() => {});
  };

  const getSourceAndView = () => {
    setViewSource(!viewSource)
  };

  const profileSourceReady =
    selectedExperimentProfile !== "" && !selectedProfileDetail.loading && !selectedProfileDetail.error;

  const duplicate = () => {
    closeMenu();
    if (!profileSourceReady) {
      return;
    }

    const baseName = selectedExperimentProfile.replace(/\.ya?ml$/i, '');
    navigate('/experiment-profiles/new', {
      state: {
        initialCode: selectedProfileDetail.source,
        initialFilename: `${baseName}_copy`,
      },
    });
  };

  const download = () => {
    closeMenu();
    const blob = new Blob([selectedProfileDetail.source], { type: "application/x-yaml" });
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.setAttribute("download", selectedExperimentProfile);
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.URL.revokeObjectURL(url);
  };

  return (
    <Grid container spacing={1}>
      <Grid size={4}>
        <Box sx={{ width: "100%", mt: 2,  display: "flex", justifyContent: "space-between" }}>
          <FormControl sx={{ minWidth: "300px" }}>
            <FormLabel id="profileSelect">Experiment profile</FormLabel>
            <Select
              labelId="profileSelect"
              variant="standard"
              value={selectedExperimentProfile}
              onChange={onSelectExperimentProfileChange}
              label="Experiment profile"
            >
              {Object.keys(experimentProfilesAvailable).map((file) => {
                const profile = experimentProfilesAvailable[file].profile;
                return (
                  <MenuItem key={file} value={file}>
                    {profile.experiment_profile_name}
                  </MenuItem>
                )
              })}
            </Select>
          </FormControl>
        </Box>
      </Grid>
      <Grid size={2} />
      <Grid size={6}>
        <Box sx={{justifyContent: "flex-end", display: "flex", width: "98%", alignSelf: "flex-end"}}>
          <Button
            variant="text"
            size="small"
            color="primary"
            aria-label="view source code"
            disabled={selectedExperimentProfile === ""}
            onClick={getSourceAndView}
          >
            <CodeIcon fontSize="small" sx={textIcon}/>
            {viewSource ? "View preview" : "View source"}
          </Button>
          <Button
            variant="text"
            size="small"
            color="primary"
            aria-label="edit source code"
            to={`/experiment-profiles/${encodeURIComponent(selectedExperimentProfile || "")}/edit`}
            component={Link}
            disabled={ selectedExperimentProfile === ''}
          >
            <EditIcon fontSize="small" sx={textIcon}/>
            Edit
          </Button>
          <span>
            <IconButton
              color="primary"
              size="small"
              aria-label={`More actions for ${selectedExperimentProfileRecord?.profile.experiment_profile_name ?? "profile"}`}
              disabled={selectedExperimentProfile === ''}
              onClick={(event) => setMenuAnchorEl(event.currentTarget)}
            >
              <MoreVertIcon fontSize="small" />
            </IconButton>
          </span>
          <Menu anchorEl={menuAnchorEl} open={Boolean(menuAnchorEl)} onClose={closeMenu}>
            <MenuItem onClick={duplicate} disabled={!profileSourceReady}>
              Duplicate
            </MenuItem>
            <MenuItem onClick={download} disabled={!profileSourceReady}>
              Download
            </MenuItem>
            <Divider />
            <MenuItem onClick={deleteProfile} sx={{ color: "secondary.main" }}>
              Delete
            </MenuItem>
          </Menu>
        </Box>
      </Grid>
      <Grid size={12}>
        {selectedExperimentProfile !== "" && !viewSource &&
          <DisplayProfile data={selectedExperimentProfileRecord.profile} comments={selectedProfileDetail.previewComments} />
        }
        {selectedExperimentProfile !== "" && viewSource &&
          <DisplaySourceCode
            sourceCode={
              selectedProfileDetail.loading
                ? "Loading..."
                : (selectedProfileDetail.error || selectedProfileDetail.source)
            }
          />
        }
      </Grid>
      {visibleStartProfileError && (
        <Grid size={12}>
          <Alert severity="error">{visibleStartProfileError}</Alert>
        </Grid>
      )}
      <Box sx={{ display: "flex", justifyContent: "flex-end", ml: 0 }}>
        <SelectButton
          variant="contained"
          color="primary"
          value={dryRun ? "execute_dry_run" : "execute"}
          onClick={() => {
            if (startInFlight) {
              return;
            }

            React.startTransition(() => {
              startProfileAction();
            });
          }}
          endIcon={dryRun ? <PlayDisabledIcon /> : <PlayArrowIcon />}
          loading={startInFlight}
          loadingPosition="end"
          disabled={startInFlight}
          onChange={({ target: { value } }) =>
            setDryRun(value === "execute_dry_run")
          }
        >
          <MenuItem value={"execute"}>Run profile</MenuItem>
          <MenuItem value={"execute_dry_run"}>Dry-run profile</MenuItem>
        </SelectButton>
      </Box>
    </Grid>
  );
}


/**
 * 2) Simple container for the “Available profiles” card.
 *    (We keep it separate just to keep the layout organized.)
 */
function RunProfilesContainer(props) {
  const { experiment } = props; // from parent

  return (
    <React.Fragment>
      <Card>
        <CardContent sx={{ p: 2 }}>
          <Typography variant="h6" component="h2" sx={{ fontWeight: "fontWeightRegular" }}>
            Available profiles
          </Typography>
          <RunExperimentProfilesContent {...props} experiment={experiment} />
        </CardContent>
      </Card>
    </React.Fragment>
  );
}


function RunningProfilesContainer() {
  const confirm = useConfirm();
  const { runningProfiles, loading, error, stopProfile } = useRunningProfiles();

  const onStop = (job_id) => {
    confirm({
      description: 'Stopping this profile early will stop executing new actions and end all actions started by it.',
      title: 'Stop profile?',
      confirmationText: 'Stop profile',
      confirmationButtonProps: {color: "primary", variant: "contained"},
      cancellationButtonProps: {color: "secondary"},
    })
      .then(({ confirmed }) => {
        if (!confirmed) return;
        return stopProfile(job_id);
      })
      .catch(() => {});
  };

  return (
    <React.Fragment>
      <Card>
        <CardContent sx={{ p: 2 }}>
          <Typography variant="h6" component="h2" gutterBottom sx={{ fontWeight: "fontWeightRegular" }}>
            Profiles running
          </Typography>
          {loading && (
            <LoadingState label="Loading running profiles" />
          )}
          {!loading && error && (
            <Alert severity="error">Unable to load running profiles. Refresh the page to try again.</Alert>
          )}
          {!loading && !error && runningProfiles.length === 0 && (
            <EmptyState>No profiles are currently running.</EmptyState>
          )}
          {!loading && runningProfiles.length > 0 && (
            <Table size="small" sx={{ mt: 0 }}>
              <TableHead>
                <TableRow>
                  <TableCell sx={{ padding: "6px 0px" }}>Profile name</TableCell>
                  <TableCell align="right">Elapsed</TableCell>
                  <TableCell align="right"></TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {runningProfiles.map((element) => (
                  <React.Fragment key={element.job_id}>
                    <TableRow>
                      <TableCell sx={{ padding: "6px 0px" }}>
                        <Chip
                          size="small"
                          icon={<ExperimentProfileIcon/>}
                          label={element.settings.experiment_profile_name}
                          sx={{maxWidth: "210px"}}
                          clickable
                          component={Link}
                          to={`/experiment-profiles/${encodeURIComponent(element.settings.profile_filename)}`}
                        />
                      </TableCell>
                      <TableCell align="right">
                        {dayjs().diff(dayjs(element.settings.start_time_utc), 'hour', true).toFixed(1)} h
                      </TableCell>
                      <TableCell align="right" sx={{ width: "100px", px: 0 }}>
                        <Button color="secondary" sx={{  p: 0 }} onClick={() => onStop(element.job_id)}>
                          Stop
                        </Button>
                      </TableCell>
                    </TableRow>
                  </React.Fragment>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>
    </React.Fragment>
  );
}


function Profiles(props) {
  const { experimentMetadata } = useExperiment();
  const { profileFilename } = useParams();
  const navigate = useNavigate();

  const [experimentProfilesAvailable, setExperimentProfilesAvailable] = React.useState({});
  const [viewSource, setViewSource] = React.useState(false);
  const [selectedProfileDetail, setSelectedProfileDetail] = React.useState({
    filename: "",
    source: "",
    previewComments: {},
    loading: false,
    error: "",
  });
  const [dryRun, setDryRun] = React.useState(false);
  const [recentRuns, setRecentRuns] = React.useState([]);
  const [recentLoading, setRecentLoading] = React.useState(false);
  const [recentError, setRecentError] = React.useState("");
  const [profilesVersion, setProfilesVersion] = React.useState(0);
  const [uploadState, setUploadState] = React.useState(INITIAL_UPLOAD_STATE);

  const selectedExperimentProfile = React.useMemo(() => {
    const availableFiles = Object.keys(experimentProfilesAvailable);
    if (availableFiles.length === 0) {
      return "";
    }

    if (profileFilename && profileFilename in experimentProfilesAvailable) {
      return profileFilename;
    }

    return availableFiles[0];
  }, [experimentProfilesAvailable, profileFilename]);

  const selectedExperimentProfileRecord = selectedExperimentProfile
    ? experimentProfilesAvailable[selectedExperimentProfile]
    : null;

  const getRecentRunDisplayName = React.useCallback(
    (runName) => {
      const profilesArray = Object.values(experimentProfilesAvailable);

      const byName = profilesArray.find(
        (p) => p.profile?.experiment_profile_name === runName
      );
      if (byName) return byName.profile.experiment_profile_name;

      const byFilename = profilesArray.find((p) => p.file === runName);
      if (byFilename) return byFilename.profile.experiment_profile_name;

      const byFilenameBase = profilesArray.find(
        (p) => p.file === `${runName}.yaml` || p.file === `${runName}.yml`
      );
      if (byFilenameBase) return byFilenameBase.profile.experiment_profile_name;

      return runName;
    },
    [experimentProfilesAvailable]
  );

  const getRecentRunFile = React.useCallback(
    (runName) => {
      const profilesArray = Object.values(experimentProfilesAvailable);

      const byName = profilesArray.find(
        (p) => p.profile?.experiment_profile_name === runName
      );
      if (byName) return byName.file;

      const byFilename = profilesArray.find((p) => p.file === runName);
      if (byFilename) return byFilename.file;

      const byFilenameBase = profilesArray.find(
        (p) => p.file === `${runName}.yaml` || p.file === `${runName}.yml`
      );
      if (byFilenameBase) return byFilenameBase.file;

      return null;
    },
    [experimentProfilesAvailable]
  );


  useDocumentTitle(props.title);

  const uploadProfile = async (event) => {
    const file = event.target.files?.[0];
    // reset so choosing the same file again still fires onChange
    event.target.value = "";
    if (!file) {
      return;
    }

    const filename = file.name.replace(/\.ya?ml$/i, "");
    setUploadState({ ...INITIAL_UPLOAD_STATE, pending: true });
    let code = "";
    try {
      code = await file.text();
      await saveNewExperimentProfile(code, filename);
    } catch (error) {
      setUploadState({
        pending: false,
        error: error?.message || "Unable to upload experiment profile.",
        code,
        filename,
      });
      return;
    }

    setUploadState(INITIAL_UPLOAD_STATE);
    setProfilesVersion((version) => version + 1);
    navigate(`/experiment-profiles/${encodeURIComponent(`${filename}.yaml`)}`);
  };

  const openUploadInEditor = () => {
    navigate('/experiment-profiles/new', {
      state: {
        initialCode: uploadState.code,
        initialFilename: uploadState.filename,
      },
    });
  };

  const fetchRecentRuns = React.useCallback(() => {
    // Wait until we know the experiment to avoid hitting `/undefined/...`
    if (!experimentMetadata.experiment) {
      setRecentRuns([]);
      setRecentLoading(false);
      return;
    }

    setRecentLoading(true);
    setRecentError("");
    fetch(`/api/experiments/${experimentPathSegment(experimentMetadata.experiment)}/experiment_profiles/recent`)
      .then((res) => {
        if (!res.ok) {
          throw new Error("Failed to load recent runs");
        }
        return res.json();
      })
      .then((data) => {
        setRecentRuns(Array.isArray(data) ? data : []);
      })
      .catch((err) => {
        console.error(err);
        setRecentError("Failed to load recent runs");
      })
      .finally(() => setRecentLoading(false));
  }, [experimentMetadata.experiment]);

  React.useEffect(() => {
    const controller = new AbortController();

    fetch("/api/experiment_profiles", { signal: controller.signal })
      .then(response => response.json())
      .then(profiles => {
        // shape: [ {file: "...", experimentProfile: {...}}, ... ]
        const profilesByKey = profiles.reduce((acc, cur) => {
          acc[cur.file] = {
            profile: cur.experimentProfile,
            fullpath: cur.fullpath,
            file: cur.file,
          };
          return acc;
        }, {});
        setExperimentProfilesAvailable(profilesByKey);
      })
      .catch((error) => {
        if (controller.signal.aborted) {
          return;
        }
        console.error("Failed to load experiment profiles:", error);
        setExperimentProfilesAvailable({});
      });

    return () => {
      controller.abort();
    };
  }, [profilesVersion]);

  React.useEffect(() => {
    fetchRecentRuns();
  }, [fetchRecentRuns]);

  React.useEffect(() => {
    if (!selectedExperimentProfile) {
      setSelectedProfileDetail({
        filename: "",
        source: "",
        previewComments: {},
        loading: false,
        error: "",
      });
      return;
    }

    const controller = new AbortController();

    setSelectedProfileDetail({
      filename: selectedExperimentProfile,
      source: "",
      previewComments: {},
      loading: true,
      error: "",
    });

    fetch(`/api/experiment_profiles/${encodeURIComponent(selectedExperimentProfile)}`, {
      method: "GET",
      signal: controller.signal,
    })
      .then((res) => {
        if (!res.ok) {
          throw new Error("Failed to load profile source");
        }
        return res.text();
      })
      .then((text) => {
        setSelectedProfileDetail({
          filename: selectedExperimentProfile,
          source: text,
          previewComments: convertYamlToProfilePreview(text).comments,
          loading: false,
          error: "",
        });
      })
      .catch((error) => {
        if (controller.signal.aborted) {
          return;
        }

        setSelectedProfileDetail({
          filename: selectedExperimentProfile,
          source: "",
          previewComments: {},
          loading: false,
          error: error.message || "Failed to load profile source",
        });
      });

    return () => {
      controller.abort();
    };
  }, [selectedExperimentProfile]);

  return (
    <RunningProfilesProvider experiment={experimentMetadata.experiment}>
      <Grid container spacing={2}>
        <Grid
          size={{
            md: 12,
            xs: 12
          }}>
          <PageHeader
            title="Experiment profiles"
            sx={{ mb: 0 }}
            actions={(
              <>
                <Button
                  to={`/experiment-profiles/new`}
                  component={Link}
                  sx={{  mr: "0px" }}
                  color="primary"
                >
                  <AddIcon fontSize="small" sx={textIcon}/>
                  Create new profile
                </Button>
                <Button
                  component="label"
                  color="primary"
                  loading={uploadState.pending}
                >
                  <UploadIcon fontSize="small" sx={textIcon}/>
                  Upload profile
                  <input
                    hidden
                    type="file"
                    accept=".yaml,.yml"
                    onChange={uploadProfile}
                    disabled={uploadState.pending}
                  />
                </Button>
                <Divider orientation="vertical" flexItem variant="middle" />
                <ManageExperimentMenu experiment={experimentMetadata.experiment}/>
              </>
            )}
          />
        </Grid>

        {uploadState.error && (
          <Grid size={12}>
            <Alert
              severity="error"
              action={(
                <Button color="inherit" size="small" onClick={openUploadInEditor}>
                  Open in editor
                </Button>
              )}
            >
              {uploadState.error}
            </Alert>
          </Grid>
        )}

        {/* Left side: For selecting a profile or running a new profile */}
        <Grid
          size={{
            md: 8,
            xs: 12
          }}>
          <RunProfilesContainer
            experiment={experimentMetadata.experiment}
            // Pass all the “lifted” states + setters
            experimentProfilesAvailable={experimentProfilesAvailable}
            selectedExperimentProfile={selectedExperimentProfile}
            selectedExperimentProfileRecord={selectedExperimentProfileRecord}
            viewSource={viewSource}
            setViewSource={setViewSource}
            selectedProfileDetail={selectedProfileDetail}
            dryRun={dryRun}
            setDryRun={setDryRun}
          />
        </Grid>

        {/* Right side: The table of running profiles with clickable Chips */}
        <Grid
          size={{
            md: 4,
            xs: 12
          }}>
          <RunningProfilesContainer />
          <Box sx={{ mt: 2 }}>
            <Card>
              <CardContent sx={{ p: 2 }}>
                <Typography variant="h6" component="h2" gutterBottom sx={{ fontWeight: "fontWeightRegular" }}>
                  Recent profile runs
                </Typography>
                {recentLoading && (
                  <Box sx={{ textAlign: "center", mt: 1 }}>
                    <CircularProgress size={33} />
                  </Box>
                )}
                {recentError && !recentLoading && (
                  <Alert severity="error">{recentError}</Alert>
                )}
                {!recentLoading && !recentError && recentRuns.length === 0 && (
                  <Typography variant="body2" component="p" color="textSecondary">
                    No recent runs yet.
                  </Typography>
                )}
                {!recentLoading && !recentError && recentRuns.length > 0 && (
                  <Table size="small" sx={{ mt: 0 }}>
                    <TableHead>
                      <TableRow>
                        <TableCell sx={{ padding: "6px 0px" }}>Profile name</TableCell>
                        <TableCell align="right">Started</TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {recentRuns.map((run, ix) => (
                        <TableRow key={`${run.started_at}-${ix}`}>
                          <TableCell sx={{ padding: "6px 0px" }}>
                            {(() => {
                              const file = getRecentRunFile(run.experiment_profile_name);
                              const label = getRecentRunDisplayName(run.experiment_profile_name);
                              if (file) {
                                return (
                                  <Chip
                                    size="small"
                                    icon={<ExperimentProfileIcon />}
                                    label={label}
                                    sx={{ maxWidth: "210px" }}
                                    clickable
                                    component={Link}
                                    to={`/experiment-profiles/${encodeURIComponent(file)}`}
                                  />
                                );
                              }
                              return (
                                <Typography variant="body2" sx={{ fontWeight: 600 }}>
                                  {label}
                                </Typography>
                              );
                            })()}
                          </TableCell>
                          <TableCell align="right">
                            {dayjs(run.started_at).local().format("MMM D, h:mm a")}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
              </CardContent>
            </Card>
          </Box>
        </Grid>

        <Grid size={12}>
          <Box component="p" sx={{ textAlign: "center", mt: "20px" }}>
            Learn more about{" "}
            <a href="https://docs.pioreactor.com/user-guide/experiment-profiles" target="_blank" rel="noopener noreferrer">
              experiment profiles
            </a>.
          </Box>
        </Grid>

      </Grid>
    </RunningProfilesProvider>
  );
}

export {Profiles, RunningProfilesContainer};
