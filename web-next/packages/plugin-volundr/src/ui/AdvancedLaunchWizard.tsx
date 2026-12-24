import { Dialog, DialogContent } from '@niuulabs/ui';
import './LaunchWizard.css';
import { FALLBACK_SESSION_DEFINITIONS, launchSpecRef } from './launchWizardModel';
export * from './launchWizardModel';
import {
  STEPS,
  BootingStep,
  ConfirmStep,
  RuntimeStep,
  SourceStep,
  StepIndicator,
  type LaunchWizardProps,
} from './LaunchWizardSteps';
export * from './LaunchWizardSteps';
import { useLaunchWizard } from './useLaunchWizard';
import { LinkedText } from './LinkedText';

export function AdvancedLaunchWizard(props: LaunchWizardProps) {
  const { open, onOpenChange } = props;
  const {
    toolServers,
    toolsError,
    sessionTools,
    bootProgress,
    bootStep,
    canGoBack,
    canLaunch,
    clusterResources,
    createdSessionId,
    credentials,
    form,
    handleApplyPreset,
    handleBack,
    handleNext,
    handleSavePreset,
    integrationCatalog,
    integrations,
    isLastStep,
    launchError,
    launching,
    manualBranches,
    branchesLoading,
    branchesError,
    optionsLoading,
    reposLoading,
    reposError,
    models,
    navigate,
    personas,
    presets,
    providerError,
    repos,
    runsAs,
    sessionDefinitions,
    step,
    targets,
    trackerLoading,
    trackerResults,
    update,
    workspaces,
  } = useLaunchWizard(props);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        title={step === 'booting' ? 'Forging\u2026' : 'Launch pod'}
        className="vol-launch-wizard"
        data-testid="launch-wizard"
      >
        <div className="niuu:flex niuu:flex-col niuu:gap-4 vol-launch-wizard__body">
          {/* Step indicator */}
          {step !== 'booting' && <StepIndicator current={step} steps={STEPS} />}

          {optionsLoading && <p role="status">Loading launch options…</p>}
          {/* Step content */}
          {step === 'source' && (
            <SourceStep
              form={form}
              update={update}
              repos={repos}
              integrations={integrations}
              branchOptions={manualBranches}
              branchesLoading={branchesLoading}
              branchesError={branchesError}
              reposLoading={reposLoading}
              reposError={reposError}
              trackerResults={trackerResults}
              trackerLoading={trackerLoading}
            />
          )}
          {step === 'runtime' && (
            <RuntimeStep
              form={form}
              update={update}
              models={models}
              personas={personas}
              workspaces={workspaces}
              targets={targets}
              credentials={credentials}
              integrations={integrations}
              clusterResources={clusterResources}
              presets={presets}
              selectedPreset={
                presets.find((preset) => launchSpecRef(preset) === form.presetId) ?? null
              }
              toolServers={toolServers}
              toolsError={toolsError}
              sessionTools={sessionTools}
              sessionDefinitions={
                sessionDefinitions.length > 0 ? sessionDefinitions : FALLBACK_SESSION_DEFINITIONS
              }
              integrationCatalog={integrationCatalog}
              providerError={providerError}
              onApplyPreset={handleApplyPreset}
              onSavePreset={handleSavePreset}
              runsAs={runsAs}
            />
          )}
          {step === 'confirm' && (
            <ConfirmStep
              form={form}
              models={models}
              integrations={integrations}
              sessionDefinitions={
                sessionDefinitions.length > 0 ? sessionDefinitions : FALLBACK_SESSION_DEFINITIONS
              }
              targets={targets}
              runsAs={runsAs.offer}
              selectedSpec={
                presets.find((preset) => launchSpecRef(preset) === form.presetId) ?? null
              }
              sessionTools={sessionTools}
            />
          )}
          {step === 'booting' && <BootingStep bootStep={bootStep} progress={bootProgress} />}
          {launchError ? (
            <div
              className="niuu:rounded niuu:border niuu:border-danger niuu:bg-bg-secondary niuu:px-3 niuu:py-2 niuu:text-xs niuu:text-danger"
              data-testid="wizard-error"
            >
              <LinkedText text={launchError} />
            </div>
          ) : null}

          {/* Footer */}
          <div className="niuu:flex niuu:items-center niuu:justify-between niuu:pt-4 niuu:border-t niuu:border-border-subtle">
            {canGoBack ? (
              <button
                className="niuu:rounded niuu:px-4 niuu:py-2 niuu:text-sm niuu:text-text-secondary niuu:hover:text-text-primary"
                onClick={handleBack}
                data-testid="wizard-back"
              >
                back
              </button>
            ) : (
              <div />
            )}
            {step === 'booting' ? (
              <button
                className="niuu:py-1 niuu:px-3 niuu:bg-brand niuu:text-bg-primary niuu:border niuu:border-brand niuu:rounded-sm niuu:cursor-pointer niuu:font-mono niuu:text-xs niuu:disabled:opacity-50"
                disabled={bootProgress < 1 || !createdSessionId || launching}
                onClick={() => {
                  if (!createdSessionId) return;
                  onOpenChange(false);
                  void navigate({
                    to: '/volundr/sessions/$sessionId',
                    params: { sessionId: createdSessionId },
                  });
                }}
                data-testid="wizard-open-pod"
              >
                {launching || bootProgress < 1 || !createdSessionId
                  ? 'booting\u2026'
                  : 'open pod \u2192'}
              </button>
            ) : (
              <button
                className="niuu:py-1 niuu:px-3 niuu:bg-brand niuu:text-bg-primary niuu:border niuu:border-brand niuu:rounded-sm niuu:cursor-pointer niuu:font-mono niuu:text-xs niuu:disabled:opacity-50"
                onClick={handleNext}
                disabled={isLastStep && !canLaunch}
                data-testid="wizard-next"
              >
                {isLastStep ? 'start session' : 'continue \u2192'}
              </button>
            )}
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}
