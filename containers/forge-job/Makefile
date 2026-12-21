IMAGE := ghcr.io/benthomasson/reasonsforge
GCR_IMAGE := us-central1-docker.pkg.dev/forge-pipeline-512303/reasonsforge/forge-job
TAG := latest
PLATFORMS := linux/amd64
JOB_NAME := forge-job
REGION := us-central1

.PHONY: build rebuild push push-gcr deploy run clean

build:
	podman build --platform $(PLATFORMS) -t $(IMAGE):$(TAG) .

rebuild:
	podman rmi $(IMAGE):$(TAG) 2>/dev/null || true
	podman build --no-cache --platform $(PLATFORMS) -t $(IMAGE):$(TAG) .

push: build
	podman push $(IMAGE):$(TAG) docker://$(IMAGE):$(TAG)

push-gcr:
	podman build --platform linux/amd64 -t $(GCR_IMAGE):$(TAG) .
	podman push $(GCR_IMAGE):$(TAG)

deploy: push-gcr
	gcloud run jobs replace job.yaml --region $(REGION) 2>/dev/null || \
	gcloud run jobs update $(JOB_NAME) --region $(REGION) --image $(GCR_IMAGE):$(TAG)

all: deploy

# Test locally: mount a sources directory and provide an API key
run:
	podman run -it \
		-v $(PWD)/test-sources:/home/forge/workspace/sources:ro \
		-e OPENAI_API_KEY=$(OPENAI_API_KEY) \
		-e MODEL=openai:gpt-4o-mini \
		$(IMAGE):$(TAG)
	#
# Test locally: mount a sources directory and provide an API key
run-bare:
	podman run -it \
		-e TASK_TYPE=$(TASK_TYPE) \
		$(IMAGE):$(TAG)

clean:
	podman rmi $(IMAGE):$(TAG) 2>/dev/null || true
	podman rmi $(GCR_IMAGE):$(TAG) 2>/dev/null || true
