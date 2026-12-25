import React, { useEffect, useState } from "react";
import { useMQTT } from "../providers/MQTTContext";
import { getJobDescriptor } from "../utils/jobs";
import SelfTestDialog from "./SelfTestDialog";

function useSelfTestJobDefinition() {
  const [definition, setDefinition] = useState(null);

  useEffect(() => {
    let isActive = true;
    getJobDescriptor("self_test")
      .then((job) => {
        if (!isActive) {
          return;
        }
        setDefinition(job);
      })
      .catch(() => {});

    return () => {
      isActive = false;
    };
  }, []);

  return definition;
}

function parsePayloadToType(payloadString, typeOfSetting) {
  if (typeOfSetting === "numeric") {
    return [null, ""].includes(payloadString) ? payloadString : parseFloat(payloadString);
  }
  if (typeOfSetting === "boolean") {
    if ([null, ""].includes(payloadString)) {
      return null;
    }
    return (["1", "true", "True", 1].includes(payloadString));
  }
  return payloadString;
}

export default function WorkerSelfTest({unit, disabled}) {
  const {client, subscribeToTopic, unsubscribeFromTopic} = useMQTT();
  const selfTestDefinition = useSelfTestJobDefinition();
  const [selfTestJob, setSelfTestJob] = useState(null);
  const selfTestExperiment = "$experiment";

  const selfTestSettingTypes = React.useMemo(() => {
    if (!selfTestDefinition) {
      return {};
    }
    return selfTestDefinition.published_settings.reduce((acc, field) => {
      acc[field.key] = field.type;
      return acc;
    }, {});
  }, [selfTestDefinition]);

  React.useEffect(() => {
    if (!selfTestDefinition) {
      return;
    }
    const publishedSettings = {};
    for (const field of selfTestDefinition.published_settings) {
      publishedSettings[field.key] = {
        value: field.default || null,
        type: field.type,
      };
    }
    setSelfTestJob({ state: null, publishedSettings });
  }, [selfTestDefinition]);

  const onSelfTestData = React.useCallback((topic, message, _packet) => {
    if (!message || !topic) return;

    const [job, setting] = topic.toString().split('/').slice(-2);
    if (job !== "self_test") {
      return;
    }
    if (setting === "$state") {
      setSelfTestJob((prev) => (prev ? { ...prev, state: message.toString() } : prev));
      return;
    }
    const payload = parsePayloadToType(message.toString(), selfTestSettingTypes[setting]);
    setSelfTestJob((prev) => {
      if (!prev) {
        return prev;
      }
      const previousSetting = prev.publishedSettings[setting] || { type: selfTestSettingTypes[setting] };
      return {
        ...prev,
        publishedSettings: {
          ...prev.publishedSettings,
          [setting]: {
            ...previousSetting,
            value: payload,
          },
        },
      };
    });
  }, [selfTestSettingTypes]);

  React.useEffect(() => {
    if (!client || !selfTestDefinition) {
      return undefined;
    }
    const baseTopic = `pioreactor/${unit}/${selfTestExperiment}/self_test`;
    const topics = [
      `${baseTopic}/$state`,
      ...selfTestDefinition.published_settings.map((setting) => `${baseTopic}/${setting.key}`),
    ];
    subscribeToTopic(topics, onSelfTestData, "WorkerCard-self-test");
    return () => {
      unsubscribeFromTopic(topics, "WorkerCard-self-test");
    };
  }, [client, onSelfTestData, selfTestDefinition, subscribeToTopic, unsubscribeFromTopic, unit]);

  return (
    <SelfTestDialog
      disabled={disabled}
      experiment={selfTestExperiment}
      unit={unit}
      selfTestState={selfTestJob?.state}
      selfTestTests={selfTestJob}
    />
  );
}
