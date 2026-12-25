import { useMemo, useState } from 'react';
import { Textarea } from '@niuulabs/ui';
import { parsePresetYaml, serializePresetYaml } from '../utils/presetYaml';
import { buildYamlRuntimeFields, yamlFormPatch, type WizardForm } from './launchWizardModel';
import { RuntimePanel, SECONDARY_BUTTON_CLASS, SectionCard } from './LaunchWizardPrimitives';

export function AdvancedRuntimeSection({
  form,
  update,
}: {
  form: WizardForm;
  update: (patch: Partial<WizardForm>) => void;
}) {
  const [showAdvanced, setShowAdvanced] = useState(form.yamlMode);
  const yamlError = useMemo(() => {
    if (!form.yamlMode) return null;
    try {
      parsePresetYaml(form.yamlContent);
      return null;
    } catch (error) {
      return error instanceof Error ? error.message : 'Invalid YAML';
    }
  }, [form.yamlMode, form.yamlContent]);

  function handleToggleYaml() {
    if (!form.yamlMode) {
      update({
        yamlMode: true,
        yamlContent: serializePresetYaml(buildYamlRuntimeFields(form)),
      });
      return;
    }
    if (!yamlError) update(yamlFormPatch(form));
  }

  return (
    <SectionCard title="Advanced" description="The system prompt, as a field or as YAML.">
      <div className="niuu:flex niuu:items-center niuu:gap-2">
        <button
          type="button"
          className={`niuu:self-start ${SECONDARY_BUTTON_CLASS}`}
          onClick={() => setShowAdvanced((value) => !value)}
        >
          {showAdvanced ? 'hide advanced' : 'show advanced'}
        </button>
        {showAdvanced ? (
          <button
            type="button"
            className={`niuu:self-start ${SECONDARY_BUTTON_CLASS}`}
            onClick={handleToggleYaml}
          >
            {form.yamlMode ? 'form view' : 'edit as yaml'}
          </button>
        ) : null}
      </div>
      {showAdvanced && form.yamlMode ? (
        <div className="niuu:flex niuu:flex-col niuu:gap-2">
          <Textarea
            value={form.yamlContent}
            onChange={(e) => update({ yamlContent: e.target.value })}
            rows={20}
            spellCheck={false}
            placeholder="Launch spec YAML"
          />
        </div>
      ) : null}
      {yamlError ? <div className="niuu:text-xs niuu:text-danger">{yamlError}</div> : null}
      {showAdvanced && !form.yamlMode ? (
        <div className="niuu:flex niuu:flex-col niuu:gap-6">
          <RuntimePanel
            title="System prompt"
            description="Override the default agent behavior for this run."
          >
            <Textarea
              value={form.systemPrompt}
              onChange={(e) => update({ systemPrompt: e.target.value })}
              rows={5}
              placeholder="Override the default system prompt"
            />
          </RuntimePanel>
        </div>
      ) : null}
    </SectionCard>
  );
}
